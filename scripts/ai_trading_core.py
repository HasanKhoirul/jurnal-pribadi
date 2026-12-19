# Logic trading yang symbol-agnostic, dipakai bareng oleh ai-tick.py (Gold) & ai-tick-currency.py (pair lain).
# Setiap proses (1 Gold + N currency) adalah proses OS terpisah dengan interpreter Python sendiri-sendiri,
# jadi objek `cfg` di bawah ini AMAN dipakai sebagai state module-level - gak ada campur data antar-instrumen
# walau semuanya import modul yang sama, karena tiap proses punya copy memori sendiri.
#
# Host (ai-tick.py / ai-tick-currency.py) wajib:
#   1. Import `cfg` dari modul ini, isi field-nya (AI_PIP_SIZE, SYMBOL, dst) sebelum manggil fungsi apapun.
#   2. Isi cfg.log_fn / cfg.send_telegram_fn / cfg.log_ai_tick_fn dengan fungsi milik host sendiri (butuh
#      TELEGRAM_BOT_TOKEN/doc_ref yang beda tiap instrumen) - modul ini gak nyimpen kredensial apapun.
#   3. Import MetaTrader5 duluan & mt5.initialize() di host SEBELUM manggil fetch_candles() dari sini.

import math
import os
import statistics
from collections import deque
from datetime import datetime, timezone, timedelta

import MetaTrader5 as mt5
import requests

# Filter entry jam istirahat/rollover (2026-10): harga gak gerak > STALE_TICK_SECONDS = market lagi jeda
# (mis. istirahat harian Gold), spread > SPREAD_MAX_MULT x median 24 jam = spread lagi melebar (rollover).
STALE_TICK_SECONDS = 120
SPREAD_MAX_MULT = 3
SPREAD_MIN_SAMPLES = 60
SPREAD_SAMPLE_MAX = 1440  # 1 sampel/menit = 24 jam
MARKET_BLOCK_LOG_MINUTES = 30
# Metode 2 (ICT): entry di harga OB. Kalau harga belum di sana, L1 jadi order tunggu (limit) - batal kalau
# gak kefill dalam sekian jam atau harga keburu sampai TP1 tanpa nyentuh entry.
ICT_LIMIT_EXPIRY_HOURS = 4


class Config:
    def __init__(self):
        self.SYMBOL = None          # nama simbol MT5 yang udah di-resolve host, wajib diisi sebelum fetch_candles()
        self.SYMBOL_LABEL = 'XAUUSD'  # buat teks pesan Telegram
        self.PRICE_DECIMALS = 2     # jumlah desimal buat nampilin harga di teks/Telegram - beda per instrumen (Gold=2, JPY pair=3, forex non-JPY=5)
        self.TIMEFRAME_MT5 = mt5.TIMEFRAME_H1
        self.TIMEFRAME_LABEL = '1h'
        self.ICT_HTF_MT5 = mt5.TIMEFRAME_H4
        self.ICT_LTF_MT5 = mt5.TIMEFRAME_M15

        # ---------- Di-override tiap tick lewat apply_master_settings() ----------
        self.AI_PIP_SIZE = 0.1
        self.AI_LOT_SIZE = 0.1
        self.AI_SL_PIPS = 50
        self.AI_SL_MODE = 'fixed'
        self.AI_ATR_MULTIPLIER = 1.5
        # Batas clamp SL adaptif ATR (pips) - BUKAN dari Master Setting, di-set host per-instrumen sekali di
        # awal (beda skala Gold vs currency, ATR pip-count Gold jauh lebih gede dari forex major biasa).
        self.ATR_SL_MIN_PIPS = 30
        self.ATR_SL_MAX_PIPS = 120
        self.AI_TP_LAYERS_PIPS = [80, 100, 150]
        self.AI_TP_MODE = 'fixed'
        self.AI_PIP_VALUE_UNIT = 'cent'
        self.AI_PIP_VALUE_PER_LOT = 1
        self.AI_LAYER_STAGGER_PIPS = 10
        self.AI_LOCK_PIPS_AFTER_TP1 = 10
        self.AI_DEEP_LOCK_TRIGGER_PIPS = 100
        self.AI_DEEP_LOCK_PIPS = 80
        self.AI_DEEP_LOCK_TIMEOUT_MINUTES = 15
        self.AI_MIN_SIGNAL_WINRATE = 35
        self.AI_WINRATE_LOOKBACK_DAYS = 14
        # 5 kesamplean noise secara statistik (Wilson score interval-nya lebar banget di n=5). Naik ke 10
        # bukan ke 20-30 kayak awalnya diusulkan - di lookback 14 hari, pair Currency yang jarang entry
        # (USDJPY cuma ~2 closed/2minggu) gak akan pernah kesampe 20-30, jadi filter-nya malah mati total
        # buat instrumen lambat. 10 kompromi: masih ningkatin reliabilitas, masih kejangkau instrumen lambat.
        self.AI_WINRATE_MIN_SAMPLES = 10
        self.AI_NEWS_PRE_MINUTES = 10
        self.AI_NEWS_POST_MINUTES = 40
        self.AI_METHOD_TWO_ENABLED = False
        self.AI_RISK_LIMIT_PCT = 10
        self.AI_RISK_PERIOD = 'monthly'
        # TP Layer 3 adaptif ATR - opt-in per instrumen (default OFF, Metode 1 doang). Sama pola kayak SL
        # adaptif ATR tapi terpisah total (field beda, TIDAK reuse AI_TP_MODE yang artinya scale-proporsional-
        # ke-SL). Clamp (di bawah) di-set host per-instrumen kayak ATR_SL_MIN_PIPS/MAX_PIPS, BUKAN dari Master Setting.
        self.AI_L3_TP_ATR_MODE = False
        self.AI_L3_TP_ATR_MULTIPLIER = 0.6
        self.L3_TP_ATR_MIN_PIPS = 90
        self.L3_TP_ATR_MAX_PIPS = 360
        # Lot menyesuaikan kalau SL lebar - terutama buat Metode 2 (ICT) yang SL-nya structural (dari
        # level sweep), BUKAN clamped ATR kayak Metode 1, jadi bisa jauh lebih lebar dari 120 pips biasa.
        # Dipicu temuan 21 Juli: SL 410 pips x 3 layer lot flat 0.1 = rugi Rp220rb dalam 1 trade.
        self.AI_LOT_SCALE_THRESHOLD1_PIPS = 150
        self.AI_LOT_SCALE_LOT1 = 0.05
        self.AI_LOT_SCALE_THRESHOLD2_PIPS = 250
        self.AI_LOT_SCALE_LOT2 = 0.03
        # Tingkat ke-3 (Agustus 2026) - Threshold 1/2 gak ngerem lagi begitu udah lewat Threshold 2, jadi
        # SL 251 pips & SL 779 pips kepakai lot yang SAMA. Ketauan dari trade ICT Gold 5 Agustus (SL 779
        # pips, lot masih 0,05, rugi Rp210rb) - pola sama kayak outlier Juli (SL 410 pips) yang mestinya
        # dicegah tingkat ini.
        self.AI_LOT_SCALE_THRESHOLD3_PIPS = 500
        self.AI_LOT_SCALE_LOT3 = 0.02
        # Timestamp in-memory (reset kalau proses direstart) - throttle alert "entry diblok" MAKS 1x per
        # AI_RISK_ALERT_THROTTLE_MINUTES, bukan boolean latch. Alasan ganti dari boolean (2026-09): sejak
        # breach check ikutan floating P/L, status blocked bisa naik-turun tiap tick pas harga muter-muter
        # deket batas limit - boolean latch bakal ngirim ulang alert tiap kali re-trigger (bisa tiap 5 menit
        # nempel di slow tick). Keputusan blok sendiri tetap real-time akurat tiap tick, cuma pengiriman
        # alert-nya yang di-throttle.
        self.risk_limit_last_alert_at = None
        self.combined_risk_last_alert_at = None
        self.account_block_last_alert_at = None
        self.market_block_last_log_at = None

        # Sampel tick di memori buat filter jam istirahat/spread (record_tick_sample). Hilang pas restart,
        # sengaja gak disimpan ke Firestore biar gak nambah write.
        self.spread_samples = deque(maxlen=SPREAD_SAMPLE_MAX)
        self.spread_last_sample_at = None
        self.tick_last_key = None
        self.tick_last_change_at = None
        self.tick_last_spread = None

        # Metode 2 (ICT) - asumsi v1, sama utk semua instrumen (lihat plan Metode 2 buat rasionalnya)
        self.AI_ICT_SWING_LOOKBACK = 2
        self.AI_ICT_CHOCH_TIMEOUT_HOURS = 24
        self.AI_ICT_DISPLACEMENT_MIN_BODY_RATIO = 0.7
        self.AI_ICT_SL_BUFFER_PIPS = 20

        self.last_signal_skip_reason = None

        # ---------- Hooks yang WAJIB disuntik host (beda kredensial/doc_ref tiap instrumen) ----------
        self.log_fn = print
        self.send_telegram_fn = lambda text: None
        self.log_ai_tick_fn = lambda outcome, detail='': None


cfg = Config()

# Batas kirim ulang alert Telegram "entry diblok" (per-instrumen ATAU gabungan) - lihat komentar
# risk_limit_last_alert_at di Config.__init__ soal alasannya.
AI_RISK_ALERT_THROTTLE_MINUTES = 60

AI_MASTER_DEFAULTS = {
    'slPips': 50, 'slMode': 'fixed', 'atrMultiplier': 1.5, 'tpLayerPips': [80, 100, 150], 'lotSize': 0.1, 'layerStaggerPips': 10,
    'lockPipsAfterTp1': 10, 'deepLockTriggerPips': 100, 'deepLockPips': 80, 'deepLockTimeoutMinutes': 15,
    'minSignalWinrate': 35, 'winrateLookbackDays': 14, 'winrateMinSamples': 10,
    'newsPreMinutes': 10, 'newsPostMinutes': 40,
    'pipValueUnit': 'cent', 'pipValuePerLot': 1,
    'tpMode': 'fixed',
    'summaryIntervalHours': 6,
    'methodTwoEnabled': False,
    'riskLimitPct': 10, 'riskPeriod': 'monthly',
    'l3TpAtrMode': False, 'l3TpAtrMultiplier': 0.6,
    'lotScaleThreshold1Pips': 150, 'lotScaleLot1': 0.05,
    'lotScaleThreshold2Pips': 250, 'lotScaleLot2': 0.03,
    'lotScaleThreshold3Pips': 500, 'lotScaleLot3': 0.02,
}


def apply_master_settings(master):
    # Sama isinya kayak apply_ai_settings() versi lama - bedanya nulis ke cfg (shared module-level state
    # per-proses), bukan `global` di file host. Dipanggil host tiap fast tick, sama persis pola sebelumnya.
    master = master or {}
    tp_layers = master.get('tpLayerPips')
    if not (isinstance(tp_layers, list) and len(tp_layers) == 3 and all(isinstance(x, (int, float)) for x in tp_layers)):
        tp_layers = AI_MASTER_DEFAULTS['tpLayerPips']
    cfg.AI_LOT_SIZE = master.get('lotSize', AI_MASTER_DEFAULTS['lotSize'])
    cfg.AI_SL_PIPS = master.get('slPips', AI_MASTER_DEFAULTS['slPips'])
    cfg.AI_SL_MODE = 'atr' if master.get('slMode') == 'atr' else 'fixed'
    cfg.AI_ATR_MULTIPLIER = master.get('atrMultiplier', AI_MASTER_DEFAULTS['atrMultiplier'])
    cfg.AI_TP_LAYERS_PIPS = tp_layers
    cfg.AI_TP_MODE = 'adaptive' if master.get('tpMode') == 'adaptive' else 'fixed'
    cfg.AI_PIP_VALUE_UNIT = 'usd' if master.get('pipValueUnit') == 'usd' else 'cent'
    cfg.AI_PIP_VALUE_PER_LOT = master.get('pipValuePerLot', AI_MASTER_DEFAULTS['pipValuePerLot'])
    cfg.AI_LAYER_STAGGER_PIPS = master.get('layerStaggerPips', AI_MASTER_DEFAULTS['layerStaggerPips'])
    cfg.AI_LOCK_PIPS_AFTER_TP1 = master.get('lockPipsAfterTp1', AI_MASTER_DEFAULTS['lockPipsAfterTp1'])
    cfg.AI_DEEP_LOCK_TRIGGER_PIPS = master.get('deepLockTriggerPips', AI_MASTER_DEFAULTS['deepLockTriggerPips'])
    cfg.AI_DEEP_LOCK_PIPS = master.get('deepLockPips', AI_MASTER_DEFAULTS['deepLockPips'])
    cfg.AI_DEEP_LOCK_TIMEOUT_MINUTES = master.get('deepLockTimeoutMinutes', AI_MASTER_DEFAULTS['deepLockTimeoutMinutes'])
    cfg.AI_MIN_SIGNAL_WINRATE = master.get('minSignalWinrate', AI_MASTER_DEFAULTS['minSignalWinrate'])
    cfg.AI_WINRATE_LOOKBACK_DAYS = master.get('winrateLookbackDays', AI_MASTER_DEFAULTS['winrateLookbackDays'])
    cfg.AI_WINRATE_MIN_SAMPLES = master.get('winrateMinSamples', AI_MASTER_DEFAULTS['winrateMinSamples'])
    cfg.AI_NEWS_PRE_MINUTES = master.get('newsPreMinutes', AI_MASTER_DEFAULTS['newsPreMinutes'])
    cfg.AI_NEWS_POST_MINUTES = master.get('newsPostMinutes', AI_MASTER_DEFAULTS['newsPostMinutes'])
    cfg.AI_METHOD_TWO_ENABLED = bool(master.get('methodTwoEnabled', AI_MASTER_DEFAULTS['methodTwoEnabled']))
    cfg.AI_RISK_LIMIT_PCT = master.get('riskLimitPct', AI_MASTER_DEFAULTS['riskLimitPct'])
    cfg.AI_RISK_PERIOD = 'weekly' if master.get('riskPeriod') == 'weekly' else 'monthly'
    cfg.AI_L3_TP_ATR_MODE = bool(master.get('l3TpAtrMode', AI_MASTER_DEFAULTS['l3TpAtrMode']))
    cfg.AI_L3_TP_ATR_MULTIPLIER = master.get('l3TpAtrMultiplier', AI_MASTER_DEFAULTS['l3TpAtrMultiplier'])
    cfg.AI_LOT_SCALE_THRESHOLD1_PIPS = master.get('lotScaleThreshold1Pips', AI_MASTER_DEFAULTS['lotScaleThreshold1Pips'])
    cfg.AI_LOT_SCALE_LOT1 = master.get('lotScaleLot1', AI_MASTER_DEFAULTS['lotScaleLot1'])
    cfg.AI_LOT_SCALE_THRESHOLD2_PIPS = master.get('lotScaleThreshold2Pips', AI_MASTER_DEFAULTS['lotScaleThreshold2Pips'])
    cfg.AI_LOT_SCALE_LOT2 = master.get('lotScaleLot2', AI_MASTER_DEFAULTS['lotScaleLot2'])
    cfg.AI_LOT_SCALE_THRESHOLD3_PIPS = master.get('lotScaleThreshold3Pips', AI_MASTER_DEFAULTS['lotScaleThreshold3Pips'])
    cfg.AI_LOT_SCALE_LOT3 = master.get('lotScaleLot3', AI_MASTER_DEFAULTS['lotScaleLot3'])


# ---------- Helper angka & indikator (pure, gak butuh cfg) ----------
def calc_sma(closes, period):
    if len(closes) < period:
        return None
    return sum(closes[-period:]) / period


def calc_rsi(closes, period=14):
    if len(closes) < period + 1:
        return None
    gains = losses = 0.0
    for i in range(len(closes) - period, len(closes)):
        diff = closes[i] - closes[i - 1]
        if diff >= 0:
            gains += diff
        else:
            losses -= diff
    avg_gain = gains / period
    avg_loss = losses / period
    if avg_loss == 0:
        return 100.0
    return 100 - (100 / (1 + (avg_gain / avg_loss)))


def calc_ema_series(values, period):
    k = 2 / (period + 1)
    series = [values[0]]
    for i in range(1, len(values)):
        series.append(values[i] * k + series[-1] * (1 - k))
    return series


def calc_macd(closes):
    if len(closes) < 35:
        return None
    ema12 = calc_ema_series(closes, 12)
    ema26 = calc_ema_series(closes, 26)
    macd_line = [a - b for a, b in zip(ema12, ema26)]
    signal_line = calc_ema_series(macd_line, 9)
    return {'macd': macd_line[-1], 'signal': signal_line[-1]}


def calc_bollinger(closes, period=20, mult=2):
    if len(closes) < period:
        return None
    sl = closes[-period:]
    mean = sum(sl) / period
    variance = sum((x - mean) ** 2 for x in sl) / period
    stdev = math.sqrt(variance)
    return {'upper': mean + mult * stdev, 'lower': mean - mult * stdev, 'mid': mean}


def calc_atr(candles, period=14):
    if len(candles) < period + 1:
        return None
    trs = []
    for i in range(len(candles) - period, len(candles)):
        c, prev_close = candles[i], candles[i - 1]['close']
        trs.append(max(c['high'] - c['low'], abs(c['high'] - prev_close), abs(c['low'] - prev_close)))
    return sum(trs) / period


def is_market_open(now):
    day = now.weekday()  # Monday=0 ... Sunday=6
    hour = now.hour
    if day == 5:  # Saturday
        return False
    if day == 6 and hour < 22:  # Sunday sebelum 22:00 UTC
        return False
    if day == 4 and hour >= 21:  # Jumat setelah 21:00 UTC
        return False
    return True


def _next_weekly_at(t, weekday, hour):
    # Waktu UTC terdekat setelah t yang jatuh di weekday (Mon=0) jam hour:00.
    cand = t.replace(hour=hour, minute=0, second=0, microsecond=0)
    cand += timedelta(days=(weekday - t.weekday()) % 7)
    if cand <= t:
        cand += timedelta(days=7)
    return cand


def market_seconds_between(start, end):
    # Hitung detik market BUKA saja antara start dan end (UTC). Weekend (Jumat 21:00 - Minggu 22:00 UTC)
    # gak dihitung, jadi timeout 3 hari gak ikut jalan waktu market tutup.
    total = 0.0
    t = start
    while t < end:
        if is_market_open(t):
            boundary = _next_weekly_at(t, 4, 21)  # Jumat 21:00 UTC market tutup
        else:
            boundary = _next_weekly_at(t, 6, 22)  # Minggu 22:00 UTC market buka lagi
        step_end = min(boundary, end)
        if is_market_open(t):
            total += (step_end - t).total_seconds()
        t = step_end
    return total


# ---------- Status akun trading (MT5) ----------
# Alert kalau akun gak terhubung > 30 menit (biar gak ribut buat putus sebentar yg nyambung lagi sendiri).
MT5_DOWN_ALERT_AFTER = timedelta(minutes=30)
_mt5_down_since = None
_mt5_down_alerted = False


def mt5_account_status():
    info = mt5.account_info()
    term = mt5.terminal_info()
    if not (term and term.connected and info):
        return {'connected': False}
    mode_names = {getattr(mt5, 'ACCOUNT_TRADE_MODE_DEMO', 0): 'demo',
                  getattr(mt5, 'ACCOUNT_TRADE_MODE_REAL', 2): 'real'}
    return {'connected': True, 'login': info.login, 'server': info.server,
            'mode': mode_names.get(info.trade_mode, 'lainnya')}


def check_mt5_connection(now, send_alert):
    global _mt5_down_since, _mt5_down_alerted
    st = mt5_account_status()
    if st['connected']:
        if _mt5_down_alerted:
            send_alert("✅ <b>Akun trading terhubung lagi</b>")
        _mt5_down_since = None
        _mt5_down_alerted = False
        return st
    if _mt5_down_since is None:
        _mt5_down_since = now
    if not _mt5_down_alerted and now - _mt5_down_since >= MT5_DOWN_ALERT_AFTER:
        mins = int((now - _mt5_down_since).total_seconds() // 60)
        send_alert(f"🔌 <b>Akun trading tidak terhubung</b>\n\nSudah {mins} menit. "
                   f"Cek login MT5 di VPS dan status akun di Exness.")
        _mt5_down_alerted = True
    return st


# Sambung ulang ke MT5 (2026-12): kalau terminal MT5 direstart (mis. LiveUpdate), koneksi IPC lama mati
# ("IPC send failed") dan gak pulih sendiri. initialize() cuma dipanggil sekali di awal, jadi harus diulang.
MT5_RECONNECT_AFTER = timedelta(seconds=60)   # tick gagal terus selama ini baru coba sambung ulang
MT5_RECONNECT_EVERY = timedelta(seconds=60)   # jeda antar percobaan
MT5_RECONNECT_TIMEOUT_MS = 30000
_tick_fail_since = None
_last_reconnect_at = None


def mt5_tick_ok():
    global _tick_fail_since, _last_reconnect_at
    _tick_fail_since = None
    _last_reconnect_at = None


def mt5_reconnect_if_stuck(now, init_kwargs):
    # Dipanggil host tiap kali ambil tick gagal. Return True kalau barusan berhasil sambung ulang.
    global _tick_fail_since, _last_reconnect_at
    if _tick_fail_since is None:
        _tick_fail_since = now
    if now - _tick_fail_since < MT5_RECONNECT_AFTER:
        return False
    if _last_reconnect_at is not None and now - _last_reconnect_at < MT5_RECONNECT_EVERY:
        return False
    _last_reconnect_at = now
    cfg.log_fn("Tick gagal terus, coba sambung ulang ke MT5...")
    mt5.shutdown()
    if not mt5.initialize(**dict(init_kwargs, timeout=MT5_RECONNECT_TIMEOUT_MS)):
        cfg.log_fn(f"Sambung ulang gagal: {mt5.last_error()}. Dicoba lagi nanti.")
        return False
    mt5.symbol_select(cfg.SYMBOL, True)
    cfg.log_fn("Sambung ulang ke MT5 berhasil.")
    return True


def mt5_entry_block_reason():
    # MT5_EXPECTED_MODE (demo/real) & MT5_LOGIN di .env. Kosong = gak dicek (perilaku lama).
    st = mt5_account_status()
    if not st['connected']:
        return 'akun trading tidak terhubung'
    expected_mode = os.environ.get('MT5_EXPECTED_MODE', '').strip().lower()
    if expected_mode and st['mode'] != expected_mode:
        return f"jenis akun {st['mode']}, harusnya {expected_mode}"
    expected_login = os.environ.get('MT5_LOGIN', '').strip()
    if expected_login and str(st['login']) != expected_login:
        return f"login {st['login']}, harusnya {expected_login}"
    return None


def record_tick_sample(tick, now):
    # Dipanggil host tiap fast tick. Catat kapan harga terakhir berubah (jam lokal, bukan tick.time,
    # biar gak tergantung zona waktu server broker) + 1 sampel spread per menit.
    key = (getattr(tick, 'time_msc', None), tick.bid, tick.ask)
    if key != cfg.tick_last_key:
        cfg.tick_last_key = key
        cfg.tick_last_change_at = now
    spread = tick.ask - tick.bid
    cfg.tick_last_spread = spread
    if spread > 0 and (cfg.spread_last_sample_at is None or now - cfg.spread_last_sample_at >= timedelta(minutes=1)):
        cfg.spread_samples.append(spread)
        cfg.spread_last_sample_at = now


def market_entry_block_reason(now):
    if cfg.tick_last_change_at is None:
        return None
    idle = (now - cfg.tick_last_change_at).total_seconds()
    if idle > STALE_TICK_SECONDS:
        return f"harga tidak bergerak {int(idle // 60)} menit (jam istirahat market)"
    if len(cfg.spread_samples) >= SPREAD_MIN_SAMPLES and cfg.tick_last_spread:
        normal = statistics.median(cfg.spread_samples)
        if normal > 0 and cfg.tick_last_spread > normal * SPREAD_MAX_MULT:
            return (f"spread melebar {cfg.tick_last_spread / cfg.AI_PIP_SIZE:.1f} pip, "
                    f"normalnya {normal / cfg.AI_PIP_SIZE:.1f} pip")
    return None


def weekend_close_due(now):
    # Jumat 18:00 WIB (11:00 UTC) ke atas: entry baru dilarang & posisi open ditutup sebelum weekend.
    return now.weekday() == 4 and now.hour >= 11


def is_high_impact_news_window_fallback(now):
    day = now.weekday()
    if day in (5, 6):
        return False
    return 12 <= now.hour < 15


def fetch_active_high_impact_news():
    try:
        res = requests.get('https://nfs.faireconomy.media/ff_calendar_thisweek.json', timeout=10)
        events = res.json()
        now_ms = datetime.now(timezone.utc).timestamp() * 1000
        for e in events:
            if e.get('impact') != 'High' or e.get('country') != 'USD':
                continue
            t = datetime.fromisoformat(e['date'].replace('Z', '+00:00')).timestamp() * 1000
            if now_ms >= t - cfg.AI_NEWS_PRE_MINUTES * 60000 and now_ms <= t + cfg.AI_NEWS_POST_MINUTES * 60000:
                return {'title': e['title'], 'time': e['date']}
        return None
    except Exception as e:
        cfg.log_fn(f"Gagal ambil kalender berita, fallback ke perkiraan jam kasar: {e}")
        now = datetime.now(timezone.utc)
        return {'title': '(perkiraan, kalender gagal diambil)', 'time': None} if is_high_impact_news_window_fallback(now) else None


_last_good_kurs = {'value': None}


def fetch_live_kurs_idr():
    # Kalau API gagal, pakai kurs terakhir yang berhasil (bukan 16000 yang jauh dari kurs asli) biar P/L Rp gak melenceng.
    try:
        res = requests.get('https://api.exchangerate-api.com/v4/latest/USD', timeout=10)
        kurs = float(res.json().get('rates', {}).get('IDR'))
        if not 10000 <= kurs <= 30000:
            raise ValueError(f"kurs di luar batas wajar: {kurs}")
        _last_good_kurs['value'] = kurs
        return kurs
    except Exception as e:
        cadangan = _last_good_kurs['value'] or 16000
        cfg.log_fn(f"Gagal ambil kurs, pakai {'kurs terakhir yang berhasil' if _last_good_kurs['value'] else 'fallback awal'} {cadangan}: {e}")
        return cadangan


def fetch_candles(count=100, timeframe=None):
    tf = timeframe if timeframe is not None else cfg.TIMEFRAME_MT5
    rates = mt5.copy_rates_from_pos(cfg.SYMBOL, tf, 0, count)
    if rates is None or len(rates) == 0:
        raise RuntimeError(f"Gagal ambil candle MT5: {mt5.last_error()}")
    return [
        {
            'time': datetime.fromtimestamp(r['time'], tz=timezone.utc).isoformat(),
            'open': float(r['open']), 'high': float(r['high']),
            'low': float(r['low']), 'close': float(r['close']),
        }
        for r in rates
    ]


def pip_to_price(pips):
    return pips * cfg.AI_PIP_SIZE


def calc_layer_pl_usc(pips, lot=None):
    lot = cfg.AI_LOT_SIZE if lot is None else lot
    return pips * (lot / 0.1) * cfg.AI_PIP_VALUE_PER_LOT


def lot_for_sl_pips(sl_pips):
    # Threshold di atas SL max Metode 1 manapun (Gold ATR-clamp 120), jadi praktiknya cuma kepakai buat
    # Metode 2 (ICT) yang SL-nya structural dari level sweep - bisa jauh lebih lebar, gak ada rem lot.
    if sl_pips > cfg.AI_LOT_SCALE_THRESHOLD3_PIPS:
        return cfg.AI_LOT_SCALE_LOT3
    if sl_pips > cfg.AI_LOT_SCALE_THRESHOLD2_PIPS:
        return cfg.AI_LOT_SCALE_LOT2
    if sl_pips > cfg.AI_LOT_SCALE_THRESHOLD1_PIPS:
        return cfg.AI_LOT_SCALE_LOT1
    return cfg.AI_LOT_SIZE


# Nama fungsi dipertahankan "usc" apa adanya (dipanggil di banyak tempat) - unit-aware lewat AI_PIP_VALUE_UNIT.
def usc_to_rupiah(usc, kurs):
    usd = usc if cfg.AI_PIP_VALUE_UNIT == 'usd' else usc / 100
    return usd * kurs


# Ganti semua `f"{harga:.2f}"` hardcode (yang cuma pas buat Gold) - jumlah desimal ikut cfg.PRICE_DECIMALS,
# beda per instrumen (Gold=2, JPY pair=3, forex non-JPY=5) biar entry/SL/TP di teks & Telegram gak kepotong.
def fmt_price(value):
    return f"{value:.{cfg.PRICE_DECIMALS}f}"


# ---------- Win-rate adaptif & sinyal Metode 1 ----------
def get_recent_signal_winrate(trade_data, signal_type):
    cutoff = datetime.now(timezone.utc) - timedelta(days=cfg.AI_WINRATE_LOOKBACK_DAYS)
    total = win = 0
    for d, trades in trade_data.items():
        try:
            if datetime.fromisoformat(d) < cutoff.replace(tzinfo=None):
                continue
        except ValueError:
            continue
        for t in trades:
            if t.get('status') != 'closed' or t.get('signalType') != signal_type:
                continue
            total += 1
            if float(t.get('pl', 0) or 0) >= 0:
                win += 1
    return (win / total) * 100 if total >= cfg.AI_WINRATE_MIN_SAMPLES else None


def compute_ai_suggestion(candles, trade_data):
    closes = [c['close'] for c in candles]
    last_close = closes[-1]
    ma20 = calc_sma(closes, 20)
    ma50 = calc_sma(closes, 50)
    rsi = calc_rsi(closes, 14)
    if ma20 is None or ma50 is None or rsi is None:
        cfg.last_signal_skip_reason = 'Data candle belum cukup buat hitung indikator.'
        return None

    trend = 'uptrend' if ma20 > ma50 else 'downtrend'
    reason_parts = [
        f"Harga saat ini {fmt_price(last_close)}.",
        f"MA20 ({fmt_price(ma20)}) {'di atas' if ma20 > ma50 else 'di bawah'} MA50 ({fmt_price(ma50)}) -> {trend}.",
        f"RSI(14) = {rsi:.1f} ({'overbought' if rsi >= 70 else 'oversold' if rsi <= 30 else 'netral'}).",
    ]
    if rsi >= 70:
        arah, signal_type = 'SELL', 'rsi_reversal'
        reason_parts.append("RSI overbought -> potensi koreksi turun.")
    elif rsi <= 30:
        arah, signal_type = 'BUY', 'rsi_reversal'
        reason_parts.append("RSI oversold -> potensi rebound naik.")
    elif trend == 'uptrend':
        arah, signal_type = 'BUY', 'trend_following'
        reason_parts.append("Trend naik & RSI netral -> peluang BUY mengikuti trend.")
    else:
        arah, signal_type = 'SELL', 'trend_following'
        reason_parts.append("Trend turun & RSI netral -> peluang SELL mengikuti trend.")

    recent_wr = get_recent_signal_winrate(trade_data, signal_type)
    if recent_wr is not None and recent_wr < cfg.AI_MIN_SIGNAL_WINRATE:
        cfg.last_signal_skip_reason = (
            f"Win rate {signal_type} {recent_wr:.0f}% dalam {cfg.AI_WINRATE_LOOKBACK_DAYS} hari terakhir "
            f"(di bawah ambang {cfg.AI_MIN_SIGNAL_WINRATE}%)."
        )
        return None

    macd = calc_macd(closes)
    if macd:
        macd_bullish = macd['macd'] > macd['signal']
        reason_parts.append(f"MACD {'bullish' if macd_bullish else 'bearish'} ({fmt_price(macd['macd'])} vs signal {fmt_price(macd['signal'])}).")
        if (arah == 'BUY' and not macd_bullish) or (arah == 'SELL' and macd_bullish):
            cfg.last_signal_skip_reason = (
                f"MACD gak konfirmasi arah {arah} (trend/RSI nunjuk {arah}, tapi MACD {'bullish' if macd_bullish else 'bearish'})."
            )
            return None

    bb = calc_bollinger(closes, 20, 2)
    if bb:
        reason_parts.append(f"Bollinger Band: harga {fmt_price(last_close)} (upper {fmt_price(bb['upper'])}, lower {fmt_price(bb['lower'])}).")

    dir_sign = 1 if arah == 'BUY' else -1
    entry = last_close
    # ATR dihitung sekali kalau salah satu (SL adaptif ATAU L3 TP adaptif) butuh - biar gak dobel komputasi
    # pas dua-duanya aktif bareng.
    atr = calc_atr(candles, 14) if (cfg.AI_SL_MODE == 'atr' or cfg.AI_L3_TP_ATR_MODE) else None
    sl_pips_used = cfg.AI_SL_PIPS
    if cfg.AI_SL_MODE == 'atr' and atr is not None:
        sl_pips_used = min(cfg.ATR_SL_MAX_PIPS, max(cfg.ATR_SL_MIN_PIPS, round((atr / cfg.AI_PIP_SIZE) * cfg.AI_ATR_MULTIPLIER)))
    sl = entry - dir_sign * pip_to_price(sl_pips_used)

    tp_pips_used = list(cfg.AI_TP_LAYERS_PIPS)
    if cfg.AI_TP_MODE == 'adaptive' and cfg.AI_SL_PIPS > 0:
        tp_pips_used = [round(sl_pips_used * (tp / cfg.AI_SL_PIPS)) for tp in cfg.AI_TP_LAYERS_PIPS]

    # Deep-lock (khusus layer terakhir) di-decouple dari AI_TP_MODE (2026-07-17) - dulu 1 flag ngatur TP+deep-lock
    # sekaligus, padahal secara konsep deep-lock harusnya nyambung ke LEBAR SL (biar skalanya konsisten sama
    # seberapa jauh SL-nya), bukan ke mode TP. Kalau slMode='fixed', sl_pips_used == AI_SL_PIPS (rasio selalu 1),
    # jadi baris ini gak ngubah apa2 buat instrumen yang belum pernah pakai SL adaptif - cuma berlaku beda kalau
    # slMode='atr'.
    deep_lock_trigger_used = cfg.AI_DEEP_LOCK_TRIGGER_PIPS
    deep_lock_pips_used = cfg.AI_DEEP_LOCK_PIPS
    if cfg.AI_SL_MODE == 'atr' and cfg.AI_SL_PIPS > 0:
        deep_lock_trigger_used = round(sl_pips_used * (cfg.AI_DEEP_LOCK_TRIGGER_PIPS / cfg.AI_SL_PIPS))
        deep_lock_pips_used = round(sl_pips_used * (cfg.AI_DEEP_LOCK_PIPS / cfg.AI_SL_PIPS))

    # TP Layer 3 adaptif ATR - opt-in per instrumen, TERPISAH dari AI_TP_MODE di atas (yang scale L1/2/3
    # proporsional ke SL). Cuma nimpa index terakhir (L3), L1/L2 tetap dari logic di atas apa adanya.
    # l3_tp_fixed_equivalent/l3_raw_pips disimpan buat dual-track log (bandingin ATR vs fixed di trade record),
    # BUKAN buat ngubah behavior - cuma keisi kalau mode ini ON & ATR berhasil dihitung.
    l3_tp_fixed_equivalent = None
    l3_raw_pips = None
    if cfg.AI_L3_TP_ATR_MODE and atr is not None:
        l3_tp_fixed_equivalent = tp_pips_used[2]
        l3_raw_pips = round((atr / cfg.AI_PIP_SIZE) * cfg.AI_L3_TP_ATR_MULTIPLIER)
        tp_pips_used[2] = min(cfg.L3_TP_ATR_MAX_PIPS, max(cfg.L3_TP_ATR_MIN_PIPS, l3_raw_pips))

    reason_parts.append(
        f"Entry {fmt_price(entry)}, SL {sl_pips_used} pips{' (adaptif ATR)' if cfg.AI_SL_MODE == 'atr' else ''} ({fmt_price(sl)}), "
        f"TP berlapis {'/'.join(map(str, tp_pips_used))} pips{' (adaptif)' if cfg.AI_TP_MODE == 'adaptive' else ''}"
        f"{' [L3 ATR-mode]' if l3_raw_pips is not None else ''}, lot {lot_for_sl_pips(sl_pips_used)} x3 layer."
    )

    return {
        'arah': arah, 'entry': entry, 'sl': sl, 'dirSign': dir_sign,
        'reasonText': ' '.join(reason_parts), 'tf': cfg.TIMEFRAME_LABEL, 'signalType': signal_type,
        'slPipsUsed': sl_pips_used, 'tpPipsUsed': tp_pips_used,
        'deepLockTriggerPipsUsed': deep_lock_trigger_used, 'deepLockPipsUsed': deep_lock_pips_used,
        'l3TpFixedEquivalent': l3_tp_fixed_equivalent, 'l3TpAtrRawPips': l3_raw_pips,
    }


# Method 1 (trend_following/rsi_reversal) & Method 2 (ICT) masing2 punya slot posisi terbuka SENDIRI -
# supaya gak rebutan/starve satu sama lain saat mau dibandingin performanya.
METHOD_GROUPS = {
    'method1': {'trend_following', 'rsi_reversal'},
    'method2': {'ict_liquidity_sweep'},
}

# Label buat semua pesan Telegram (sinyal baru, update posisi, trade selesai, ditutup berita) - dulu cuma
# Metode 2 yang ditandain, Metode 1 dibiarin kosong (implicit) sampai kebukti bikin bingung pas 2 metode
# jalan bareng (notifikasi Layer 1 kena TP dari Metode 2 nempel sama Layer 1 kena SL dari Metode 1, keliatan
# kontradiktif kalau gak ada tag jelas). Sekarang keduanya eksplisit & konsisten.
SIGNAL_TYPE_LABELS = {
    'trend_following': 'Metode 1 (Trend-Following)',
    'rsi_reversal': 'Metode 1 (RSI Reversal)',
    'ict_liquidity_sweep': 'Metode 2 (ICT)',
}


def signal_type_label(signal_type):
    return SIGNAL_TYPE_LABELS.get(signal_type, signal_type or '-')


def find_open_ai_trade_for_group(ai_trade_data, signal_types):
    for date_key, trades in ai_trade_data.items():
        for i, t in enumerate(trades):
            if t.get('status') == 'open' and t.get('signalType') in signal_types:
                return {'dateKey': date_key, 'index': i, 'trade': t}
    return None


def today_wib_date_str():
    now_wib = datetime.now(timezone.utc) + timedelta(hours=7)
    return now_wib.strftime('%Y-%m-%d')


def format_rupiah(value):
    return f"Rp{value:,.0f}".replace(',', '.')


def _sum_closed_pl(trades):
    closed = [t for t in trades if t.get('status') == 'closed']
    return sum(float(t.get('pl', 0) or 0) for t in closed), len(closed)


def get_today_pl(ai_trade_data):
    return _sum_closed_pl(ai_trade_data.get(today_wib_date_str(), []))


def get_current_week_pl(ai_trade_data):
    now_wib = datetime.now(timezone.utc) + timedelta(hours=7)
    monday_str = (now_wib - timedelta(days=now_wib.weekday())).strftime('%Y-%m-%d')
    total, count = 0.0, 0
    for date_str, trades in ai_trade_data.items():
        if date_str < monday_str:
            continue
        t, c = _sum_closed_pl(trades)
        total += t
        count += c
    return total, count


def get_current_month_pl(ai_trade_data):
    now_wib = datetime.now(timezone.utc) + timedelta(hours=7)
    month_prefix = now_wib.strftime('%Y-%m')
    total, count = 0.0, 0
    for date_str, trades in ai_trade_data.items():
        if not date_str.startswith(month_prefix):
            continue
        t, c = _sum_closed_pl(trades)
        total += t
        count += c
    return total, count


def get_all_time_pl(ai_trade_data, archive_summary=None):
    total, count = 0.0, 0
    for trades in ai_trade_data.values():
        t, c = _sum_closed_pl(trades)
        total += t
        count += c
    for month in (archive_summary or {}).values():
        total += float(month.get('pl', 0) or 0)
        count += int(month.get('count', 0) or 0)
    return total, count


# ---------- Arsip riwayat trade (batas 1 MiB per dokumen Firestore & egress) ----------
# Trade lama dipindah ke subkoleksi <dokumen instrumen>/tradeArchive/<YYYY-MM>. Urutannya SALIN -> BACA ULANG
# & COCOKKAN -> baru HAPUS dari dokumen aktif. Gagal di tengah = data tetap di dokumen aktif, aman diulang.
ARCHIVE_KEEP_DAYS = 35
ARCHIVE_SUBCOLLECTION = 'tradeArchive'


def plan_archive(ai_trade_data, now, keep_days):
    # {bulan: {tanggal: [trade]}} - tanggal yang masih punya trade open / belum beres di broker dilewati.
    cutoff = (now + timedelta(hours=7) - timedelta(days=keep_days)).strftime('%Y-%m-%d')
    plan = {}
    for date_str, trades in ai_trade_data.items():
        if date_str >= cutoff:
            continue
        if any(t.get('status') != 'closed' or _needs_broker_sync(t) for t in trades):
            continue
        plan.setdefault(date_str[:7], {})[date_str] = trades
    return plan


def archive_old_trades(doc_ref, ai_trade_data, now):
    # Return jumlah trade yang dipindah. ai_trade_data ikut dipangkas di memori, biar tulisan bot
    # berikutnya (merge) gak menghidupkan lagi tanggal yang sudah dihapus.
    from google.cloud.firestore_v1 import DELETE_FIELD
    from google.cloud.firestore_v1.field_path import FieldPath

    plan = plan_archive(ai_trade_data, now, max(ARCHIVE_KEEP_DAYS, int(cfg.AI_WINRATE_LOOKBACK_DAYS) + 7))
    moved = 0
    for month, dates in sorted(plan.items()):
        arch_ref = doc_ref.collection(ARCHIVE_SUBCOLLECTION).document(month)
        arch_ref.set({'aiTradeData': dates}, merge=True)
        saved = (arch_ref.get().to_dict() or {}).get('aiTradeData', {})
        if any(saved.get(d) != trades for d, trades in dates.items()):
            raise RuntimeError(f"Arsip {month} gak cocok dengan aslinya, penghapusan dibatalkan.")
        total, count = get_all_time_pl(saved)
        update = {FieldPath('aiTradeData', d).to_api_repr(): DELETE_FIELD for d in dates}
        update[FieldPath('aiArchiveSummary', month).to_api_repr()] = {'pl': total, 'count': count}
        doc_ref.update(update)  # satu operasi: hapus tanggal lama + catat ringkasannya
        for d in dates:
            moved += len(ai_trade_data.pop(d))
    return moved


def compute_floating_pl(ai_trade_data, bid, ask, live_kurs):
    # Jumlahin P/L layer yang MASIH OPEN (belum closed) across SEMUA trade - dipakai buat risk check
    # real-time (2026-09), beda dari loop floating di send_periodic_summary() yang cuma ambil 1 trade
    # per grup Metode buat notifikasi teks (sengaja gak direfactor jadi 1 - lihat plan Pilar 2).
    total = 0.0
    for trades in ai_trade_data.values():
        for trade in trades:
            if trade.get('status') == 'closed':
                continue
            dir_sign = 1 if trade.get('arah') == 'BUY' else -1
            px = exit_price_for(trade.get('arah'), bid, ask)
            for ly in trade.get('layers', []):
                if ly.get('status') != 'open':
                    continue
                pips = ((px - ly['entry']) * dir_sign) / cfg.AI_PIP_SIZE
                total += usc_to_rupiah(calc_layer_pl_usc(pips, ly.get('lot', cfg.AI_LOT_SIZE)), live_kurs)
    return total


def write_risk_summary(root_ref, label, ai_trade_data, ai_modal_awal, floating_pl):
    # Ringkasan risiko kecil per instrumen (ditulis tiap slow tick). Cek gabungan baca ringkasan ini,
    # BUKAN dokumen penuh (histori trade bisa ratusan KB - baca 6 dokumen penuh 6 proses tiap 5 menit
    # bikin egress Firestore naik puluhan GB/bulan).
    week_pl, _ = get_current_week_pl(ai_trade_data)
    month_pl, _ = get_current_month_pl(ai_trade_data)
    root_ref.collection('riskSummary').document(label).set({
        'floatingPl': float(floating_pl),
        'weekPl': float(week_pl),
        'monthPl': float(month_pl),
        'modal': float(ai_modal_awal or 0),
        'limitPct': float(cfg.AI_RISK_LIMIT_PCT or 0),
        'period': cfg.AI_RISK_PERIOD,
    })


def fetch_all_instruments_snapshot(root_ref):
    # One-time read ringkasan (bukan listener), 6 dokumen kecil per call.
    return [{'label': s.id, **(s.to_dict() or {})} for s in root_ref.collection('riskSummary').stream()]


def compute_combined_risk_status(instruments):
    combined_limit = 0.0
    combined_loss = 0.0
    for inst in instruments:
        period_pl = inst['weekPl'] if inst['period'] == 'weekly' else inst['monthPl']
        total_pl = period_pl + inst['floatingPl']
        combined_limit += inst['modal'] * (inst['limitPct'] / 100)
        if total_pl < 0:
            combined_loss += abs(total_pl)
    return combined_loss, combined_limit


def auto_open_ai_position(ai_trade_data, sug, ai_modal_awal, floating_pl=0.0):
    if not sug:
        return False
    if weekend_close_due(datetime.now(timezone.utc)):
        return False
    block = mt5_entry_block_reason()
    if block:
        cfg.log_fn(f"Entry diblok: {block}.")
        now = datetime.now(timezone.utc)
        if cfg.account_block_last_alert_at is None or (now - cfg.account_block_last_alert_at) >= timedelta(minutes=AI_RISK_ALERT_THROTTLE_MINUTES):
            cfg.account_block_last_alert_at = now
            cfg.send_telegram_fn(f"🚫 <b>Entry {cfg.SYMBOL_LABEL} diblok: {block}</b>\n\n"
                                 f"Ada sinyal tapi gak dibuka. Cek login MT5 di VPS dan isi .env.")
        return False
    now = datetime.now(timezone.utc)
    tick = mt5.symbol_info_tick(cfg.SYMBOL)
    if tick is not None:
        record_tick_sample(tick, now)  # spread detik ini, bukan sisa fast tick sebelumnya
    market_block = market_entry_block_reason(now)
    if market_block:
        # Berlaku buat simulasi & broker (sama-sama gak dibuka). Gak kirim Telegram, cuma log - log Firestore di-throttle.
        cfg.last_signal_skip_reason = f"Sinyal ada tapi entry ditunda: {market_block}."
        cfg.log_fn(cfg.last_signal_skip_reason)
        if cfg.market_block_last_log_at is None or now - cfg.market_block_last_log_at >= timedelta(minutes=MARKET_BLOCK_LOG_MINUTES):
            cfg.market_block_last_log_at = now
            cfg.log_ai_tick_fn('market_block', cfg.last_signal_skip_reason)
        return False
    if sug['signalType'] == 'ict_liquidity_sweep' and tick is not None:
        sug = apply_ict_entry_mode(sug, tick.bid, tick.ask)
        if not sug:
            cfg.last_signal_skip_reason = 'Sinyal Metode 2 batal: harga udah lewat SL.'
            cfg.log_fn(cfg.last_signal_skip_reason)
            return False
    is_limit = sug.get('entryMode') == 'limit'

    # Hard-stop risk limit - GABUNGAN Metode 1+2 (1 modal, 1 limit per instrumen, bukan 2 anggaran
    # terpisah), dan sejak 2026-09 GABUNGAN closed+floating (bukan closed doang) - posisi yang masih
    # open & udah rugi besar sekarang ikut kehitung real-time, gak nunggu closed dulu baru keblok.
    if cfg.AI_RISK_LIMIT_PCT and ai_modal_awal:
        period_pl, _ = (get_current_week_pl(ai_trade_data) if cfg.AI_RISK_PERIOD == 'weekly'
                         else get_current_month_pl(ai_trade_data))
        total_pl = period_pl + floating_pl
        risk_limit = ai_modal_awal * (cfg.AI_RISK_LIMIT_PCT / 100)
        period_label = 'minggu' if cfg.AI_RISK_PERIOD == 'weekly' else 'bulan'
        if total_pl < 0 and abs(total_pl) >= risk_limit:
            cfg.log_fn(f"Entry diblok: limit risk {cfg.AI_RISK_LIMIT_PCT}%/{period_label} kesentuh "
                       f"(rugi closed+floating {format_rupiah(abs(total_pl))} dari batas {format_rupiah(risk_limit)}).")
            now = datetime.now(timezone.utc)
            should_alert = (cfg.risk_limit_last_alert_at is None or
                             (now - cfg.risk_limit_last_alert_at) >= timedelta(minutes=AI_RISK_ALERT_THROTTLE_MINUTES))
            if should_alert:
                cfg.risk_limit_last_alert_at = now
                cfg.send_telegram_fn(
                    f"🚨 <b>Entry Diblok - Limit Risk Kesentuh ({cfg.SYMBOL_LABEL})</b>\n\n"
                    f"Rugi closed+floating {period_label} ini {format_rupiah(abs(total_pl))}, lewat batas "
                    f"{cfg.AI_RISK_LIMIT_PCT}% modal ({format_rupiah(risk_limit)}).\n"
                    f"Entry baru DITAHAN sampai {period_label} berikutnya atau limit dinaikkan."
                )
            return False
        cfg.risk_limit_last_alert_at = None

    date_str = today_wib_date_str()
    ai_trade_data.setdefault(date_str, [])
    layers = []
    tp_pips_used = sug['tpPipsUsed']
    # SL pips sama buat ke-3 layer (cuma entry price yang staggered), jadi lot yang di-scale juga sama.
    lot_used = lot_for_sl_pips(sug['slPipsUsed'])
    for i, tp_pips in enumerate(tp_pips_used):
        layer_entry = sug['entry'] - sug['dirSign'] * pip_to_price(i * cfg.AI_LAYER_STAGGER_PIPS)
        layer = {
            'tpPips': tp_pips,
            'entry': layer_entry,
            'tp': layer_entry + sug['dirSign'] * pip_to_price(tp_pips),
            'sl': layer_entry - sug['dirSign'] * pip_to_price(sug['slPipsUsed']),
            'lot': lot_used,
            'status': 'open' if i == 0 and not is_limit else 'pending',
            'pl': 0,
            'slMoved': False,
        }
        if i == len(tp_pips_used) - 1:
            layer['deepLockTriggerPips'] = sug['deepLockTriggerPipsUsed']
            layer['deepLockPips'] = sug['deepLockPipsUsed']
            # Dual-track L3 TP adaptif ATR - .get() (bukan akses langsung) krn sug dari Metode 2 (ICT) gak
            # punya key ini sama sekali. None kalau mode-nya OFF atau ATR gagal dihitung.
            layer['tpPipsFixedEquivalent'] = sug.get('l3TpFixedEquivalent')
            layer['tpPipsAtrRaw'] = sug.get('l3TpAtrRawPips')
        layers.append(layer)
    trade = {
        'arah': sug['arah'], 'tf': sug['tf'], 'entry': sug['entry'], 'sl': layers[0]['sl'],
        'layers': layers, 'alasan': sug['reasonText'], 'signalType': sug['signalType'],
        'status': 'open', 'pl': 0,
        'openedAt': datetime.now(timezone.utc).isoformat(), 'closedAt': None,
    }
    if is_limit:
        trade['entryMode'] = 'limit'
        trade['entryExpiresAt'] = (now + timedelta(hours=ICT_LIMIT_EXPIRY_HOURS)).isoformat()
    ai_trade_data[date_str].append(trade)
    cfg.log_fn(f"{'Order tunggu dipasang' if is_limit else 'Entry baru dibuka'}: {sug['arah']} @ {fmt_price(sug['entry'])} "
               f"(layer2/3 pending di {fmt_price(layers[1]['entry'])} / {fmt_price(layers[2]['entry'])}, lot {lot_used}).")
    if is_limit:
        head = (f"🟡 <b>ORDER TUNGGU {sug['arah']} {cfg.SYMBOL_LABEL} — {signal_type_label(sug['signalType'])}</b>\n\n"
                f"<b>Entry kalau harga sampai:</b> <code>{fmt_price(sug['entry'])}</code>\n"
                f"<i>Batal kalau {ICT_LIMIT_EXPIRY_HOURS} jam gak kesentuh atau harga keburu sampai TP1.</i>\n")
    else:
        head = (f"🟢 <b>SINYAL {sug['arah']} {cfg.SYMBOL_LABEL} — {signal_type_label(sug['signalType'])}</b>\n\n"
                f"<b>Entry:</b> <code>{fmt_price(sug['entry'])}</code>\n")
    cfg.send_telegram_fn(
        head +
        f"<b>SL:</b> <code>{fmt_price(layers[0]['sl'])}</code> ({sug['slPipsUsed']} pips)\n"
        f"<b>Lot:</b> <code>{lot_used}</code> x3 layer"
        f"{' (⚠️ mengecil, SL lebar)' if lot_used < cfg.AI_LOT_SIZE else ''}\n\n"
        f"<b>TP1:</b> <code>{fmt_price(layers[0]['tp'])}</code>\n"
        f"<b>TP2:</b> <code>{fmt_price(layers[1]['tp'])}</code>\n"
        f"<b>TP3:</b> <code>{fmt_price(layers[2]['tp'])}</code>\n\n"
        f"📝 <i>{sug['reasonText']}</i>"
    )
    place_broker_orders(sug, trade)
    return True


# ---------- Order ke broker (MT5) ----------
# Simulasi tetap jadi acuan (P/L, Telegram, web). Order broker NGIKUT simulasi: entry dikirim pas simulasi
# buka posisi, lalu tiap fast tick sync_all_with_broker() nyamain broker ke simulasi (tutup, batalkan, geser
# SL). Satu-satunya arah sebaliknya: kalau broker duluan nutup (SL/TP kesentuh di antara 2 tick 10 detik),
# layer simulasi ikut ditutup pakai harga deal broker.
# Mode dari .env ORDER_MODE: live / dry-run / off. Kosong = live kalau akun demo, dry-run kalau bukan -
# akun real WAJIB ORDER_MODE=live eksplisit.
MAX_SLIPPAGE_PIPS = 5
BROKER_RETRY_SECONDS = 60
_broker_last_attempt = {}
_broker_alerted = set()


def order_mode():
    m = os.environ.get('ORDER_MODE', '').strip().lower()
    if m in ('live', 'dry-run', 'off'):
        return m
    st = mt5_account_status()
    return 'live' if st.get('connected') and st.get('mode') == 'demo' else 'dry-run'


def _method_of(signal_type):
    return next(m for m, types in METHOD_GROUPS.items() if signal_type in types)


def _deviation(ex):
    return ex.deviation_points(cfg.SYMBOL, MAX_SLIPPAGE_PIPS, cfg.AI_PIP_SIZE)


def _broker_alert_once(key, text):
    if key in _broker_alerted:
        return
    _broker_alerted.add(key)
    cfg.send_telegram_fn(text)


def _broker_due(key, now):
    # Retry aksi broker yang gagal maks 1x per BROKER_RETRY_SECONDS, biar gak nembak MT5 tiap 10 detik.
    last = _broker_last_attempt.get(key)
    if last is not None and (now - last).total_seconds() < BROKER_RETRY_SECONDS:
        return False
    _broker_last_attempt[key] = now
    return True


def place_broker_orders(sug, trade):
    mode = order_mode()
    if mode == 'off':
        return
    dry = mode != 'live'
    try:
        import mt5_executor as ex
        info = mt5.symbol_info(cfg.SYMBOL)
        magic = ex.magic_for(cfg.SYMBOL_LABEL, _method_of(sug['signalType']))
        deviation = _deviation(ex)
        for i, layer in enumerate(trade['layers']):
            lot = ex.normalize_lot(layer['lot'], info.volume_min, info.volume_step, info.volume_max)
            if lot is None:
                cfg.log_fn(f"[order L{i+1}] lot {layer['lot']} di bawah minimum broker, di-skip.")
                if i == 0:
                    return
                continue
            comment = f"{cfg.SYMBOL_LABEL} L{i+1}"
            market_l1 = i == 0 and layer['status'] == 'open'
            if market_l1:
                make = lambda: ex.build_market_order(cfg.SYMBOL, sug['arah'], lot, layer['sl'], layer['tp'], magic, comment, deviation)
            else:
                make = lambda: ex.build_limit_order(cfg.SYMBOL, sug['arah'], lot, layer['entry'], layer['sl'], layer['tp'], magic, comment)
            result = ex.send_with_retry(make, dry_run=dry)
            final = result['final']
            if dry:
                cfg.log_fn(f"[DRY-RUN order L{i+1}] {final['request']}")
                continue
            if result['action'] != 'ok':
                err = f"{final.get('retcode')} {final.get('comment')}"
                layer['brokerError'] = err
                cfg.log_fn(f"[order L{i+1}] GAGAL: {err}")
                cfg.send_telegram_fn(f"⚠️ <b>Order L{i+1} {cfg.SYMBOL_LABEL} gagal ke broker</b>\n\n{err}\n"
                                     f"Simulasi tetap jalan seperti biasa.")
                if i == 0:
                    return  # L1 gagal: L2/L3 jangan dipasang tanpa L1
                continue
            layer['ticket'] = final['ticket']
            cfg.log_fn(f"[order L{i+1}] terkirim, tiket {final['ticket']}.")
            if market_l1:
                requested = final['request']['price']
                fill = final.get('price') or requested
                layer['brokerEntry'] = fill
                slip = abs(fill - requested) / cfg.AI_PIP_SIZE
                if slip > MAX_SLIPPAGE_PIPS:
                    _cancel_trade_for_slippage(trade, slip)
                    return
    except Exception as e:
        cfg.log_fn(f"[order] error saat kirim order: {e}")


def _cancel_trade_for_slippage(trade, slip):
    # L1 kena slippage lewat batas: L2/L3 gak dipasang, simulasi ditutup, posisi broker L1 ditutup
    # di fast tick berikutnya lewat sync (layer-nya udah gak aktif di simulasi).
    for ly in trade['layers']:
        if ly['status'] == 'open':
            ly['status'] = 'slippage_close'
        elif ly['status'] == 'pending':
            ly['status'] = 'cancelled'
        ly['pl'] = 0
    trade['pl'] = 0
    trade['status'] = 'closed'
    trade['closedAt'] = datetime.now(timezone.utc).isoformat()
    cfg.log_fn(f"[order L1] slippage {slip:.1f} pips > {MAX_SLIPPAGE_PIPS}, posisi dibatalkan.")
    cfg.send_telegram_fn(f"⚠️ <b>Entry {cfg.SYMBOL_LABEL} dibatalkan: slippage {slip:.1f} pips</b>\n\n"
                         f"Batas {MAX_SLIPPAGE_PIPS} pips. Posisi di broker langsung ditutup.")


def _resolve_layer_from_deal(trade, idx, deal, live_kurs):
    ly = trade['layers'][idx]
    dir_sign = 1 if trade['arah'] == 'BUY' else -1
    pips = ((deal.price - ly['entry']) * dir_sign) / cfg.AI_PIP_SIZE
    if deal.reason == mt5.DEAL_REASON_TP:
        status = 'tp'
    elif deal.reason == mt5.DEAL_REASON_SL:
        status = 'be' if pips >= 0 else 'sl'
    else:
        status = 'broker_closed'
    ly['status'] = status
    ly['pl'] = usc_to_rupiah(calc_layer_pl_usc(pips, ly.get('lot', cfg.AI_LOT_SIZE)), live_kurs)
    notes = [f"Layer {idx + 1} ditutup broker duluan ({status.upper()}, {pips:.1f} pips)."]
    if idx == 0 and status == 'tp':
        for other in trade['layers'][1:]:
            if other['status'] == 'open' and not other['slMoved']:
                other['sl'] = other['entry'] + dir_sign * pip_to_price(cfg.AI_LOCK_PIPS_AFTER_TP1)
                other['slMoved'] = True
    if idx == 0 and status != 'broker_closed':
        cancel_pending_siblings(trade)
    return notes


def _finalize_trade(trade, now):
    active = [ly for ly in trade['layers'] if ly['status'] in ('open', 'pending')]
    trade['pl'] = sum(ly.get('pl', 0) for ly in trade['layers'] if ly['status'] not in ('open', 'pending'))
    if not active and trade.get('status') != 'closed':
        trade['status'] = 'closed'
        trade['closedAt'] = now.isoformat()


def _needs_broker_sync(trade):
    return any(ly.get('ticket') and not ly.get('brokerDone') for ly in trade.get('layers', []))


def sync_all_with_broker(ai_trade_data, live_kurs, now):
    # Return (changed, notes). Gak nambah baca/tulis Firestore - cuma panggilan ke MT5 lokal.
    if order_mode() != 'live':
        return False, []
    import mt5_executor as ex
    changed, notes = False, []
    for trades in ai_trade_data.values():
        for trade in trades:
            if not _needs_broker_sync(trade):
                continue
            try:
                c, n = _sync_trade(ex, trade, live_kurs, now)
            except Exception as e:
                cfg.log_fn(f"[sync broker] error: {e}")
                continue
            if c:
                _finalize_trade(trade, now)
                changed = True
            notes += n
    return changed, notes


def _sync_trade(ex, trade, live_kurs, now):
    changed, notes = False, []
    tol = cfg.AI_PIP_SIZE / 2
    for idx, ly in enumerate(trade['layers']):
        ticket = ly.get('ticket')
        if not ticket or ly.get('brokerDone'):
            continue
        sim_active = ly['status'] in ('open', 'pending')

        pos = ex.find_position(ticket)
        if pos is not None:
            if not sim_active:
                if _broker_due(('close', ticket), now):
                    res = ex.send_with_retry(lambda: ex.build_close_position(pos, _deviation(ex)), dry_run=False)
                    if res['action'] == 'ok':
                        cfg.log_fn(f"[sync broker] L{idx+1} tiket {ticket} ditutup (simulasi: {ly['status']}).")
                    else:
                        err = f"{res['final'].get('retcode')} {res['final'].get('comment')}"
                        cfg.log_fn(f"[sync broker] gagal tutup L{idx+1} tiket {ticket}: {err}")
                        _broker_alert_once(('close', ticket), f"⚠️ <b>Gagal tutup posisi {cfg.SYMBOL_LABEL} L{idx+1} di broker</b>\n\n"
                                                              f"{err}\nDicoba lagi tiap menit. Cek MT5.")
                continue  # brokerDone diisi pas deal penutupnya kebaca di tick berikutnya
            if ly['status'] == 'pending':
                ly['status'] = 'open'
                changed = True
                notes.append(f"Layer {idx + 1} kefill di broker.")
            if abs(pos.sl - ly['sl']) > tol and _broker_due(('sl', ticket), now):
                res = ex.modify_sl_verified(lambda: ex.build_modify_sl(cfg.SYMBOL, ticket, ly['sl'], ly['tp']),
                                            cfg.SYMBOL, ticket, ly['sl'], tol, dry_run=False)
                if res['action'] == 'ok':
                    cfg.log_fn(f"[sync broker] SL L{idx+1} digeser ke {fmt_price(ly['sl'])}.")
                else:
                    cfg.log_fn(f"[sync broker] gagal geser SL L{idx+1}: {res['action']}")
                    _broker_alert_once(('sl', ticket, ly['sl']), f"⚠️ <b>Gagal geser SL {cfg.SYMBOL_LABEL} L{idx+1} di broker</b>\n\n"
                                                                 f"Target SL {fmt_price(ly['sl'])}. Bot tetap tutup posisi kalau harga sampai SL simulasi.")
            continue

        order = ex.find_order(ticket)
        if order is not None:
            if not sim_active and _broker_due(('remove', ticket), now):
                res = ex.send_with_retry(lambda: ex.build_remove_order(ticket), dry_run=False)
                if res['action'] == 'ok':
                    ly['brokerDone'] = True
                    changed = True
                    cfg.log_fn(f"[sync broker] order pending L{idx+1} tiket {ticket} dibatalkan.")
                else:
                    cfg.log_fn(f"[sync broker] gagal batalkan order L{idx+1}: {res['final'].get('retcode')}")
            continue

        deals = ex.position_deals(ticket)
        out = ex.closing_deal(deals)
        if out is not None:
            if sim_active:
                notes += _resolve_layer_from_deal(trade, idx, out, live_kurs)
            ly['brokerDone'] = True
            ly['brokerProfit'] = round(sum(ex.net_pl_by_position(deals).values()), 2)
            changed = True
        elif ly['status'] != 'open':
            # Order pending hilang tanpa pernah kefill (dibatalkan/kedaluwarsa di broker), atau simulasi
            # udah tutup & broker gak punya jejak apa-apa. Layer 'open' tanpa jejak dibiarkan, dicek lagi
            # tick berikutnya (histori deal kadang telat kebaca).
            if ly['status'] == 'pending':
                ly['status'] = 'cancelled'
                ly['pl'] = 0
                notes.append(f"Layer {idx + 1} pending hilang di broker, ikut dibatalkan.")
            ly['brokerDone'] = True
            changed = True
    return changed, notes


def cancel_pending_for_pause(ai_trade_data, now):
    # Pause aktif: order pending (layer 2/3 yang belum kefill) dibatalkan, posisi yang udah open tetap jalan.
    changed, notes = False, []
    for trades in ai_trade_data.values():
        for trade in trades:
            if trade.get('status') != 'open':
                continue
            if any(ly['status'] == 'pending' for ly in trade.get('layers', [])):
                for ly in trade['layers']:  # termasuk L1 order tunggu ICT
                    if ly['status'] == 'pending':
                        ly['status'] = 'cancelled'
                        ly['pl'] = 0
                _finalize_trade(trade, now)
                changed = True
                notes.append(f"{signal_type_label(trade.get('signalType'))}: order pending dibatalkan (pause aktif).")
    return changed, notes


def emergency_close_all(ai_trade_data, bid, ask, live_kurs, now):
    # Tombol "Tutup Semua Posisi" di web. Simulasi ditutup di harga sekarang; posisi broker yang tercatat
    # ditutup lewat sync_all_with_broker(). Posisi/order broker milik bot yang GAK tercatat di simulasi
    # juga disapu di sini.
    closed = 0
    for trades in ai_trade_data.values():
        for trade in trades:
            if trade.get('status') == 'open' and force_close_all_layers_at_market(trade, bid, ask, live_kurs, 'emergency_close', now):
                _finalize_trade(trade, now)
                closed += 1
    if order_mode() == 'live':
        try:
            import mt5_executor as ex
            tracked = {ly.get('ticket') for trades in ai_trade_data.values() for t in trades for ly in t.get('layers', [])}
            magics = {ex.magic_for(cfg.SYMBOL_LABEL, m) for m in METHOD_GROUPS}
            positions, orders = ex.positions_and_orders_by_magics(cfg.SYMBOL, magics)
            for p in positions:
                if p.ticket not in tracked:
                    ex.send_with_retry(lambda: ex.build_close_position(p, _deviation(ex)), dry_run=False)
            for o in orders:
                if o.ticket not in tracked:
                    ex.send_with_retry(lambda: ex.build_remove_order(o.ticket), dry_run=False)
        except Exception as e:
            cfg.log_fn(f"[tutup darurat] error sapu posisi broker: {e}")
    return closed


# ---------- Metode 2: ICT/SMC Liquidity Sweep ----------
# State-machine 3 langkah, persisten lewat Firestore field `ictState` (survive restart & antar-tick):
#   idle -> (sweep H4 kedeteksi) -> awaiting_choch -> (CHoCH M15 confirmed) -> ready -> (dibuka) -> idle
ICT_STATE_DEFAULT = {
    'phase': 'idle', 'direction': None, 'sweepAt': None, 'sweepLevel': None,
    'sweptHtfCandleTime': None, 'readyEntry': None, 'readySl': None,
    'readyTpPipsUsed': None, 'readyAlasan': None,
}


def _find_swings(candles, lookback):
    # Fractal sederhana: candle dianggap swing high/low kalau high/low-nya paling ekstrem dibanding
    # `lookback` candle sebelum & sesudahnya. Return list terurut naik berdasar index (item terakhir = terbaru).
    highs, lows = [], []
    n = len(candles)
    for i in range(lookback, n - lookback):
        window = candles[i - lookback:i + lookback + 1]
        if candles[i]['high'] == max(c['high'] for c in window):
            highs.append((i, candles[i]['high']))
        if candles[i]['low'] == min(c['low'] for c in window):
            lows.append((i, candles[i]['low']))
    return highs, lows


def _body_to_wick_ratio(candle):
    total_range = candle['high'] - candle['low']
    if total_range <= 0:
        return 0.0
    return abs(candle['close'] - candle['open']) / total_range


def detect_htf_sweep(htf_candles):
    # Cek candle H4 terakhir yang closed: nembus swing high/low sebelumnya TAPI close balik masuk range
    # lagi (rejection wick) - signature standar "liquidity sweep".
    if len(htf_candles) < cfg.AI_ICT_SWING_LOOKBACK * 2 + 3:
        return None
    prior, last = htf_candles[:-1], htf_candles[-1]
    highs, lows = _find_swings(prior, cfg.AI_ICT_SWING_LOOKBACK)
    if highs:
        swing_high = highs[-1][1]
        if last['high'] > swing_high and last['close'] < swing_high:
            return {'direction': 'SELL', 'sweepLevel': last['high'], 'candleTime': last['time']}
    if lows:
        swing_low = lows[-1][1]
        if last['low'] < swing_low and last['close'] > swing_low:
            return {'direction': 'BUY', 'sweepLevel': last['low'], 'candleTime': last['time']}
    return None


def detect_ltf_choch(ltf_candles, ict_state):
    # Cari swing M15 yang terbentuk SETELAH sweep, lalu tunggu candle yang closenya nembus swing itu
    # (Change of Character) DAN memenuhi filter displacement (body-to-wick >=70%, divalidasi 2 sumber materi).
    sweep_at = ict_state.get('sweepAt')
    if not sweep_at:
        return None
    sweep_dt = datetime.fromisoformat(sweep_at)
    post_sweep = [c for c in ltf_candles if datetime.fromisoformat(c['time']) >= sweep_dt]
    if len(post_sweep) < cfg.AI_ICT_SWING_LOOKBACK * 2 + 3:
        return None

    direction = ict_state.get('direction')
    highs, lows = _find_swings(post_sweep, cfg.AI_ICT_SWING_LOOKBACK)

    if direction == 'SELL' and lows:
        idx, level = lows[-1]
        for c in post_sweep[idx + 1:]:
            if c['close'] < level:
                if _body_to_wick_ratio(c) >= cfg.AI_ICT_DISPLACEMENT_MIN_BODY_RATIO:
                    return {'chochCandle': c, 'chochLevel': level}
                return None  # structure break tanpa displacement cukup - bukan CHoCH valid, tunggu sweep baru
    elif direction == 'BUY' and highs:
        idx, level = highs[-1]
        for c in post_sweep[idx + 1:]:
            if c['close'] > level:
                if _body_to_wick_ratio(c) >= cfg.AI_ICT_DISPLACEMENT_MIN_BODY_RATIO:
                    return {'chochCandle': c, 'chochLevel': level}
                return None
    return None


def _ict_tp_pips(sl_pips):
    return ([round(sl_pips * (tp / cfg.AI_SL_PIPS)) for tp in cfg.AI_TP_LAYERS_PIPS]
            if cfg.AI_SL_PIPS > 0 else list(cfg.AI_TP_LAYERS_PIPS))


def apply_ict_entry_mode(sug, bid, ask):
    # Harga sekarang udah sama/lebih bagus dari OB -> masuk market di harga sekarang (SL tetap di level sweep,
    # pips SL/TP dihitung ulang). Belum sampai -> L1 order tunggu di harga OB. Dulu L1 langsung dianggap
    # kefill di harga OB walau harga masih jauh (beda 60-100 pip Gold vs broker, cek 17 Okt).
    market = ask if sug['arah'] == 'BUY' else bid
    better = market <= sug['entry'] if sug['arah'] == 'BUY' else market >= sug['entry']
    if not better:
        return dict(sug, entryMode='limit')
    sl_pips = ((market - sug['sl']) * sug['dirSign']) / cfg.AI_PIP_SIZE
    if sl_pips <= 0:
        return None  # harga udah lewat SL, setup batal
    return dict(sug, entry=market, slPipsUsed=round(sl_pips), tpPipsUsed=_ict_tp_pips(sl_pips), entryMode='market')


def build_ict_ready_suggestion(ltf_candles, choch, ict_state):
    direction = ict_state['direction']
    dir_sign = 1 if direction == 'BUY' else -1
    choch_candle = choch['chochCandle']
    choch_idx = next((i for i, c in enumerate(ltf_candles) if c['time'] == choch_candle['time']), None)
    if choch_idx is None:
        return None

    # Order Block = candle M15 terakhir berlawanan warna sebelum leg displacement yang bikin CHoCH.
    ob_candle = None
    for i in range(choch_idx - 1, -1, -1):
        c = ltf_candles[i]
        is_down_close = c['close'] < c['open']
        if direction == 'SELL' and not is_down_close:
            ob_candle = c
            break
        if direction == 'BUY' and is_down_close:
            ob_candle = c
            break
    if ob_candle is None:
        return None

    entry = (ob_candle['high'] + ob_candle['low']) / 2
    sl = ict_state['sweepLevel'] - dir_sign * pip_to_price(cfg.AI_ICT_SL_BUFFER_PIPS)
    sl_pips_used = abs((entry - sl) / cfg.AI_PIP_SIZE)
    if sl_pips_used <= 0:
        return None

    tp_pips_used = _ict_tp_pips(sl_pips_used)
    reason = (
        f"[Metode 2 - ICT] Sweep {direction} @ {fmt_price(ict_state['sweepLevel'])}, CHoCH M15 confirmed, "
        f"entry OB midpoint {fmt_price(entry)}, SL {sl_pips_used:.0f} pips."
    )
    return {
        'arah': direction, 'entry': entry, 'sl': sl, 'dirSign': dir_sign,
        'reasonText': reason, 'tf': 'M15', 'signalType': 'ict_liquidity_sweep',
        'slPipsUsed': round(sl_pips_used), 'tpPipsUsed': tp_pips_used,
        'deepLockTriggerPipsUsed': cfg.AI_DEEP_LOCK_TRIGGER_PIPS, 'deepLockPipsUsed': cfg.AI_DEEP_LOCK_PIPS,
    }


def run_ict_state_machine(ict_state, ai_trade_data):
    # Return (new_ict_state, ready_sug_or_None). Dipanggil tiap slow tick kalau AI_METHOD_TWO_ENABLED &
    # slot method2 kosong. Progres state machine (deteksi sweep/CHoCH) tetap jalan lepas dari kondisi
    # market/news - itu cuma analisa struktur harga historis, bukan aksi eksekusi.
    state = dict(ICT_STATE_DEFAULT, **(ict_state or {}))
    try:
        if state['phase'] == 'idle':
            htf_candles = fetch_candles(60, cfg.ICT_HTF_MT5)
            sweep = detect_htf_sweep(htf_candles)
            if sweep and sweep['candleTime'] != state.get('sweptHtfCandleTime'):
                state.update({
                    'phase': 'awaiting_choch', 'direction': sweep['direction'],
                    'sweepLevel': sweep['sweepLevel'], 'sweepAt': datetime.now(timezone.utc).isoformat(),
                    'sweptHtfCandleTime': sweep['candleTime'],
                })
                cfg.log_ai_tick_fn('ict_sweep', f"Metode 2: sweep {sweep['direction']} @ {fmt_price(sweep['sweepLevel'])} kedeteksi (H4), nunggu CHoCH M15.")
            return state, None

        if state['phase'] == 'awaiting_choch':
            sweep_at = datetime.fromisoformat(state['sweepAt'])
            if datetime.now(timezone.utc) - sweep_at > timedelta(hours=cfg.AI_ICT_CHOCH_TIMEOUT_HOURS):
                cfg.log_ai_tick_fn('ict_timeout', f"Metode 2: sweep {state['direction']} @ {fmt_price(state['sweepLevel'])} basi, gak ada CHoCH dlm {cfg.AI_ICT_CHOCH_TIMEOUT_HOURS} jam, reset.")
                return dict(ICT_STATE_DEFAULT), None

            ltf_candles = fetch_candles(120, cfg.ICT_LTF_MT5)
            choch = detect_ltf_choch(ltf_candles, state)
            if not choch:
                return state, None
            sug = build_ict_ready_suggestion(ltf_candles, choch, state)
            if not sug:
                return dict(ICT_STATE_DEFAULT), None
            state.update({
                'phase': 'ready', 'readyEntry': sug['entry'], 'readySl': sug['sl'],
                'readyTpPipsUsed': sug['tpPipsUsed'], 'readyAlasan': sug['reasonText'],
            })
            cfg.log_ai_tick_fn('ict_ready', sug['reasonText'])
            return state, None

        if state['phase'] == 'ready':
            wr = get_recent_signal_winrate(ai_trade_data, 'ict_liquidity_sweep')
            if wr is not None and wr < cfg.AI_MIN_SIGNAL_WINRATE:
                return state, None  # winrate lg rendah, tahan buka - state 'ready' tetap disimpan, dicoba lagi tick berikutnya
            direction = state['direction']
            sug = {
                'arah': direction, 'entry': state['readyEntry'], 'sl': state['readySl'],
                'dirSign': 1 if direction == 'BUY' else -1,
                'reasonText': state['readyAlasan'], 'tf': 'M15', 'signalType': 'ict_liquidity_sweep',
                'slPipsUsed': round(abs((state['readyEntry'] - state['readySl']) / cfg.AI_PIP_SIZE)),
                'tpPipsUsed': state['readyTpPipsUsed'],
                'deepLockTriggerPipsUsed': cfg.AI_DEEP_LOCK_TRIGGER_PIPS, 'deepLockPipsUsed': cfg.AI_DEEP_LOCK_PIPS,
            }
            return state, sug
    except RuntimeError as e:
        # fetch_candles() lempar RuntimeError spesifik buat kegagalan MT5 (misal disconnect sesaat) -
        # itu transient, JANGAN reset progres sweep/CHoCH yang udah kesimpan - skip tick ini, coba lagi
        # tick berikutnya dengan state yang sama persis.
        cfg.log_fn(f"Metode 2 (ICT) gagal ambil candle MT5 (transient), state dipertahankan: {e}")
        return state, None
    except Exception as e:
        # Error lain di luar dugaan (bukan soal koneksi MT5) - state-nya sendiri berpotensi udah gak
        # konsisten, lebih aman reset ke idle daripada lanjutin dengan data yang gak jelas benar/enggak.
        cfg.log_fn(f"Metode 2 (ICT) state machine error, reset ke idle: {e}")
        return dict(ICT_STATE_DEFAULT), None
    return state, None


# ---------- Manajemen posisi (generic per-trade, gak peduli signalType/instrumen) ----------
def cancel_pending_siblings(trade):
    for ly in trade['layers'][1:]:
        if ly['status'] == 'pending':
            ly['status'] = 'cancelled'
            ly['pl'] = 0


def exit_price_for(arah, bid, ask):
    return bid if arah == 'BUY' else ask


def entry_price_for(arah, bid, ask):
    # Sisi harga yang relevan buat cek pending order kefill: BUY limit nunggu ask turun ke level,
    # SELL limit nunggu bid naik ke level - mirip cara broker matching order beneran.
    return ask if arah == 'BUY' else bid


def check_and_close_position_tick(trade, bid, ask, live_kurs, now):
    if not trade.get('openedAt'):
        trade['openedAt'] = now.isoformat()
    layers = trade.get('layers')
    if not layers:
        return {'changed': False, 'allResolved': False, 'notes': []}

    dir_sign = 1 if trade['arah'] == 'BUY' else -1
    changed = False
    notes = []

    def not_resolved(ly):
        return ly['status'] in ('open', 'pending')

    for idx, ly in enumerate(layers):
        if ly['status'] == 'pending':
            fill_price = entry_price_for(trade['arah'], bid, ask)
            filled = fill_price <= ly['entry'] if trade['arah'] == 'BUY' else fill_price >= ly['entry']
            if filled:
                ly['status'] = 'open'
                changed = True
                notes.append(f"Layer {idx + 1} pending kefill di {fmt_price(ly['entry'])}.")

        if ly['status'] != 'open':
            continue
        layer_entry = ly.get('entry', trade['entry'])
        sl_price = ly.get('sl', trade['sl'])
        px = exit_price_for(trade['arah'], bid, ask)

        sl_hit = px <= sl_price if trade['arah'] == 'BUY' else px >= sl_price
        if sl_hit:
            pips_at_sl = ((sl_price - layer_entry) * dir_sign) / cfg.AI_PIP_SIZE
            ly['status'] = 'be' if pips_at_sl >= 0 else 'sl'
            ly['pl'] = usc_to_rupiah(calc_layer_pl_usc(pips_at_sl, ly.get('lot', cfg.AI_LOT_SIZE)), live_kurs)
            changed = True
            notes.append(f"Layer {idx + 1} kena {ly['status'].upper()} ({pips_at_sl:.1f} pips).")
            if idx == 0:
                cancel_pending_siblings(trade)
            continue

        tp_hit = px >= ly['tp'] if trade['arah'] == 'BUY' else px <= ly['tp']
        if tp_hit:
            ly['status'] = 'tp'
            ly['pl'] = usc_to_rupiah(calc_layer_pl_usc(ly['tpPips'], ly.get('lot', cfg.AI_LOT_SIZE)), live_kurs)
            changed = True
            notes.append(f"Layer {idx + 1} kena TP (+{ly['tpPips']} pips).")
            if idx == 0:
                for l in layers[1:]:
                    if l['status'] == 'open' and not l['slMoved']:
                        l['sl'] = l['entry'] + dir_sign * pip_to_price(cfg.AI_LOCK_PIPS_AFTER_TP1)
                        l['slMoved'] = True
                cancel_pending_siblings(trade)
                notes.append(f"Layer 2 & 3 dikunci +{cfg.AI_LOCK_PIPS_AFTER_TP1} pips, sisa pending dibatalkan.")
            continue

        if idx == len(layers) - 1:
            # Baca dari layer itu sendiri dulu (dibekukan pas entry, biar konsisten sama kondisi ATR waktu trade dibuka) - fallback ke konstanta global buat trade lama sebelum fitur TP Adaptif ada.
            trigger = ly.get('deepLockTriggerPips', cfg.AI_DEEP_LOCK_TRIGGER_PIPS)
            lock_pips = ly.get('deepLockPips', cfg.AI_DEEP_LOCK_PIPS)
            pips_now = ((px - layer_entry) * dir_sign) / cfg.AI_PIP_SIZE
            if pips_now >= trigger and not ly.get('deepLockAt'):
                ly['sl'] = layer_entry + dir_sign * pip_to_price(lock_pips)
                ly['slMoved'] = True
                ly['deepLockAt'] = now.isoformat()
                changed = True
                notes.append(f"Layer terakhir tembus {trigger} pips, SL dikunci +{lock_pips} pips.")
            if ly.get('deepLockAt'):
                elapsed_min = (now - datetime.fromisoformat(ly['deepLockAt'])).total_seconds() / 60
                if elapsed_min >= cfg.AI_DEEP_LOCK_TIMEOUT_MINUTES:
                    pips_at_close = ((px - layer_entry) * dir_sign) / cfg.AI_PIP_SIZE
                    ly['status'] = 'timeout_lock'
                    ly['pl'] = usc_to_rupiah(calc_layer_pl_usc(pips_at_close, ly.get('lot', cfg.AI_LOT_SIZE)), live_kurs)
                    changed = True
                    notes.append(f"Layer terakhir timeout {cfg.AI_DEEP_LOCK_TIMEOUT_MINUTES} menit setelah lock, ditutup ({pips_at_close:.1f} pips).")

    if trade.get('entryExpiresAt') and all(ly['status'] == 'pending' for ly in layers):
        px = exit_price_for(trade['arah'], bid, ask)
        tp1_passed = px >= layers[0]['tp'] if trade['arah'] == 'BUY' else px <= layers[0]['tp']
        expired = now >= datetime.fromisoformat(trade['entryExpiresAt'])
        if tp1_passed or expired:
            for ly in layers:
                ly['status'] = 'cancelled'
                ly['pl'] = 0
            changed = True
            notes.append("Order tunggu gak kefill: " + ("harga keburu sampai TP1." if tp1_passed
                         else f"lewat {ICT_LIMIT_EXPIRY_HOURS} jam.") + " Dibatalkan.")

    opened_time = datetime.fromisoformat(trade['openedAt'])
    still_active = any(not_resolved(ly) for ly in layers)
    if still_active and weekend_close_due(now):
        if force_close_all_layers_at_market(trade, bid, ask, live_kurs, 'weekend_close', now):
            changed = True
            notes.append("Jumat sore, posisi ditutup sebelum weekend.")
        still_active = False
    if still_active and market_seconds_between(opened_time, now) >= timedelta(days=3).total_seconds():
        for ly in layers:
            if ly['status'] == 'pending':
                ly['status'] = 'cancelled'
                ly['pl'] = 0
                changed = True
                continue
            if ly['status'] != 'open':
                continue
            layer_entry = ly.get('entry', trade['entry'])
            px = exit_price_for(trade['arah'], bid, ask)
            pips_moved = ((px - layer_entry) * dir_sign) / cfg.AI_PIP_SIZE
            ly['status'] = 'timeout'
            ly['pl'] = usc_to_rupiah(calc_layer_pl_usc(pips_moved, ly.get('lot', cfg.AI_LOT_SIZE)), live_kurs)
            changed = True
        notes.append("Posisi lewat 3 hari jam market buka, ditutup paksa (timeout).")

    if not changed:
        return {'changed': False, 'allResolved': False, 'notes': []}

    trade['pl'] = sum(ly['pl'] for ly in layers if not not_resolved(ly))
    all_resolved = not any(not_resolved(ly) for ly in layers)
    if all_resolved:
        trade['status'] = 'closed'
        trade['closedAt'] = now.isoformat()
    return {'changed': True, 'allResolved': all_resolved, 'notes': notes}


def force_close_all_layers_at_market(trade, bid, ask, live_kurs, status_label, now):
    layers = trade.get('layers')
    if not layers:
        return False
    dir_sign = 1 if trade['arah'] == 'BUY' else -1
    px = exit_price_for(trade['arah'], bid, ask)
    changed = False
    for ly in layers:
        if ly['status'] == 'pending':
            ly['status'] = 'cancelled'
            ly['pl'] = 0
            changed = True
            continue
        if ly['status'] != 'open':
            continue
        layer_entry = ly.get('entry', trade['entry'])
        pips_moved = ((px - layer_entry) * dir_sign) / cfg.AI_PIP_SIZE
        ly['status'] = status_label
        ly['pl'] = usc_to_rupiah(calc_layer_pl_usc(pips_moved, ly.get('lot', cfg.AI_LOT_SIZE)), live_kurs)
        changed = True
    if not changed:
        return False
    trade['pl'] = sum(ly['pl'] for ly in layers if ly['status'] != 'open')
    if all(ly['status'] != 'open' for ly in layers):
        trade['status'] = 'closed'
        trade['closedAt'] = now.isoformat()
    return True
