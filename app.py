import csv
import io
import math
from datetime import date, datetime, timedelta
from functools import wraps

import requests
from flask import (
    Flask,
    Response,
    flash,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import check_password_hash, generate_password_hash

app = Flask(__name__)
app.config["SECRET_KEY"] = "aurum-vault-bi-crisis-simulator-2026"
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///aurum_vault_bi.db"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

db = SQLAlchemy(app)

# ==============================================================================
# KONFIGURACJA AKTYWÓW I GOTOWYCH STRATEGII KRYZYSOWYCH
# ==============================================================================

ASSETS_META = {
    "XAU": {"name": "Złoto (1g NBP)", "short": "Złoto (XAU)", "color": "#D97706", "unit": "PLN/g"},
    "CHF": {"name": "Frank szwajcarski", "short": "CHF", "color": "#0F4C3A", "unit": "PLN"},
    "EUR": {"name": "Euro", "short": "EUR", "color": "#2563EB", "unit": "PLN"},
    "USD": {"name": "Dolar amerykański", "short": "USD", "color": "#7C3AED", "unit": "PLN"},
    "GBP": {"name": "Funt brytyjski", "short": "GBP", "color": "#DB2777", "unit": "PLN"},
    "PLN": {"name": "Gotówka (PLN)", "short": "Gotówka PLN", "color": "#64748B", "unit": "PLN"},
}

STRATEGY_COLORS = ["#0F4C3A", "#D97706", "#2563EB", "#7C3AED", "#DC2626", "#0891B2"]

FALLBACK_BASE_PRICES = {
    "XAU": 358.40,
    "CHF": 4.5620,
    "EUR": 4.2710,
    "USD": 3.9580,
    "GBP": 5.1150,
    "PLN": 1.0000,
}


# ==============================================================================
# MODELE BAZY DANYCH (ORM SQLAlchemy — 4 powiązane tabele)
# ==============================================================================


class User(db.Model):
    __tablename__ = "users"
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    portfolios = db.relationship("PortfolioStrategy", backref="user", lazy=True, cascade="all, delete-orphan")


class PortfolioStrategy(db.Model):
    __tablename__ = "portfolios"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    name = db.Column(db.String(100), nullable=False)
    initial_capital = db.Column(db.Float, nullable=False, default=10000.0)
    start_date = db.Column(db.String(10), nullable=False)  # YYYY-MM-DD
    end_date = db.Column(db.String(10), nullable=False)    # YYYY-MM-DD

    # Alokacja wagowa w % (suma = 100%)
    w_xau = db.Column(db.Integer, nullable=False, default=50)
    w_chf = db.Column(db.Integer, nullable=False, default=30)
    w_eur = db.Column(db.Integer, nullable=False, default=20)
    w_usd = db.Column(db.Integer, nullable=False, default=0)
    w_gbp = db.Column(db.Integer, nullable=False, default=0)
    w_pln = db.Column(db.Integer, nullable=False, default=0)

    notes = db.Column(db.String(250), default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class MarketQuoteCache(db.Model):
    __tablename__ = "market_quotes"
    id = db.Column(db.Integer, primary_key=True)
    asset_code = db.Column(db.String(10), nullable=False, index=True)
    quote_date = db.Column(db.String(10), nullable=False, index=True)
    price_pln = db.Column(db.Float, nullable=False)

    __table_args__ = (db.UniqueConstraint("asset_code", "quote_date", name="uq_asset_date"),)


class SimulationHistory(db.Model):
    __tablename__ = "simulation_logs"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    strategy_name = db.Column(db.String(100), nullable=False)
    period_label = db.Column(db.String(40), nullable=False)
    final_value_pln = db.Column(db.Float, nullable=False)
    roi_pct = db.Column(db.Float, nullable=False)
    volatility_pct = db.Column(db.Float, nullable=False)
    recorded_at = db.Column(db.DateTime, default=datetime.utcnow)


# ==============================================================================
# INTEGRACJA Z API NARODOWEGO BANKU POLSKI (ZŁOTO + WALUTY)
# ==============================================================================


def normalize_date_window(start_str: str, end_str: str) -> tuple[str, str]:
    """Waliduje zakres dat pod wymogi API NBP (max 360 dni, nie w przyszłości)."""
    today = date.today()
    try:
        d_end = datetime.strptime(end_str, "%Y-%m-%d").date()
    except Exception:
        d_end = today

    if d_end > today:
        d_end = today

    try:
        d_start = datetime.strptime(start_str, "%Y-%m-%d").date()
    except Exception:
        d_start = d_end - timedelta(days=180)

    if d_start >= d_end:
        d_start = d_end - timedelta(days=30)

    if (d_end - d_start).days > 360:
        d_start = d_end - timedelta(days=360)

    return d_start.strftime("%Y-%m-%d"), d_end.strftime("%Y-%m-%d")


def fetch_nbp_series(asset_code: str, start_date: str, end_date: str) -> tuple[dict[str, float], bool]:
    """
    Pobiera rzeczywiste notowania z API NBP dla zadanego przedziału dat:
    - XAU: https://api.nbp.pl/api/cenyzlota/{start}/{end}/?format=json
    - USD, EUR, CHF, GBP: https://api.nbp.pl/api/exchangerates/rates/a/{code}/{start}/{end}/?format=json
    Zapisuje notowania w lokalnej bazie SQLite (MarketQuoteCache).
    """
    code = asset_code.upper().strip()
    if code == "PLN":
        return {}, True

    if code == "XAU":
        url = f"https://api.nbp.pl/api/cenyzlota/{start_date}/{end_date}/?format=json"
    else:
        url = f"https://api.nbp.pl/api/exchangerates/rates/a/{code.lower()}/{start_date}/{end_date}/?format=json"

    series: dict[str, float] = {}
    is_live = False

    try:
        resp = requests.get(url, timeout=5)
        resp.raise_for_status()
        data = resp.json()

        if code == "XAU":
            for item in data:
                d_str = item["data"]
                val = float(item["cena"])
                series[d_str] = val
        else:
            for item in data.get("rates", []):
                d_str = item["effectiveDate"]
                val = float(item["mid"])
                series[d_str] = val

        if series:
            is_live = True
            # Zapis / aktualizacja w SQLite cache
            existing = {
                row.quote_date: row
                for row in MarketQuoteCache.query.filter(
                    MarketQuoteCache.asset_code == code,
                    MarketQuoteCache.quote_date >= start_date,
                    MarketQuoteCache.quote_date <= end_date,
                ).all()
            }
            for d_str, val in series.items():
                if d_str in existing:
                    existing[d_str].price_pln = val
                else:
                    db.session.add(MarketQuoteCache(asset_code=code, quote_date=d_str, price_pln=val))
            db.session.commit()
    except Exception:
        # Próba odczytu z lokalnego cache SQLite
        cached_rows = (
            MarketQuoteCache.query.filter(
                MarketQuoteCache.asset_code == code,
                MarketQuoteCache.quote_date >= start_date,
                MarketQuoteCache.quote_date <= end_date,
            )
            .order_by(MarketQuoteCache.quote_date.asc())
            .all()
        )
        if cached_rows:
            series = {r.quote_date: r.price_pln for r in cached_rows}

    return series, is_live


def fetch_latest_spot_prices() -> tuple[dict[str, dict], bool]:
    """Pobiera aktualne notowania spot oraz zmianę 30-dniową dla paska rynkowego."""
    end_d = date.today().strftime("%Y-%m-%d")
    start_d = (date.today() - timedelta(days=45)).strftime("%Y-%m-%d")
    spots = {}
    any_live = False

    for code in ["XAU", "CHF", "EUR", "USD", "GBP"]:
        series, live = fetch_nbp_series(code, start_d, end_d)
        if live:
            any_live = True
        if series:
            sorted_dates = sorted(series.keys())
            first_p = series[sorted_dates[0]]
            last_p = series[sorted_dates[-1]]
            chg_pct = round(((last_p - first_p) / first_p) * 100, 2) if first_p > 0 else 0.0
            spots[code] = {
                "code": code,
                "name": ASSETS_META[code]["name"],
                "unit": ASSETS_META[code]["unit"],
                "price": round(last_p, 4 if code != "XAU" else 2),
                "change_30d": chg_pct,
                "date": sorted_dates[-1],
            }
        else:
            base_p = FALLBACK_BASE_PRICES[code]
            spots[code] = {
                "code": code,
                "name": ASSETS_META[code]["name"],
                "unit": ASSETS_META[code]["unit"],
                "price": base_p,
                "change_30d": 0.0,
                "date": end_d,
            }

    return spots, any_live


# ==============================================================================
# SILNIK SYMULACJI PORTFELA KRYZYSOWEGO (ROI, ODCHYLENIE STD., MAX DRAWDOWN)
# ==============================================================================


def simulate_portfolio(strategy: PortfolioStrategy, idx: int = 0) -> dict:
    """
    Symuluje dzień po dniu wartość portfela na prawdziwych danych rynkowych NBP.
    Oblicza: wartość końcową (PLN), zysk/stratę (PLN), ROI (%), odchylenie standardowe
    stóp zwrotu (ryzyko), maksymalne obsunięcie kapitału (Max Drawdown %) oraz udział aktywów.
    """
    start_d, end_d = normalize_date_window(strategy.start_date, strategy.end_date)
    weights = {
        "XAU": strategy.w_xau / 100.0,
        "CHF": strategy.w_chf / 100.0,
        "EUR": strategy.w_eur / 100.0,
        "USD": strategy.w_usd / 100.0,
        "GBP": strategy.w_gbp / 100.0,
        "PLN": strategy.w_pln / 100.0,
    }

    raw_series: dict[str, dict[str, float]] = {}
    all_dates_set = set()
    any_live = False

    for code, w in weights.items():
        if code == "PLN":
            continue
        s, live = fetch_nbp_series(code, start_d, end_d)
        if live:
            any_live = True
        raw_series[code] = s
        all_dates_set.update(s.keys())

    sorted_dates = sorted(all_dates_set)

    # Jeśli brak danych z sieci i cache (tryb całkowicie offline), generujemy spójny szereg bazowy
    if len(sorted_dates) < 2:
        d0 = datetime.strptime(start_d, "%Y-%m-%d").date()
        d1 = datetime.strptime(end_d, "%Y-%m-%d").date()
        cur = d0
        sorted_dates = []
        while cur <= d1:
            if cur.weekday() < 5:
                sorted_dates.append(cur.strftime("%Y-%m-%d"))
            cur += timedelta(days=1)
        for code in ["XAU", "CHF", "EUR", "USD", "GBP"]:
            base = FALLBACK_BASE_PRICES[code]
            raw_series[code] = {
                d_str: round(base * (1.0 + 0.0003 * i + 0.004 * math.sin(i * 0.35 + len(code))), 4)
                for i, d_str in enumerate(sorted_dates)
            }

    # Wyrównanie szeregów czasowych (forward-fill + backfill pierwszego notowania)
    aligned_prices: dict[str, list[float]] = {"PLN": [1.0] * len(sorted_dates)}
    for code in ["XAU", "CHF", "EUR", "USD", "GBP"]:
        s = raw_series.get(code, {})
        if not s:
            aligned_prices[code] = [FALLBACK_BASE_PRICES[code]] * len(sorted_dates)
            continue
        first_known_date = min(s.keys())
        last_val = s[first_known_date]
        filled = []
        for d_str in sorted_dates:
            if d_str in s:
                last_val = s[d_str]
            filled.append(last_val)
        aligned_prices[code] = filled

    # Obliczenie krzywej kapitału dzień po dniu
    capital = float(strategy.initial_capital)
    equity_curve: list[float] = []
    normalized_curve: list[float] = []  # Indeks 100 pkt na start (do porównywania strategii o różnym kapitale!)

    for t in range(len(sorted_dates)):
        portfolio_mult = 0.0
        for code, w in weights.items():
            if w <= 0:
                continue
            p0 = aligned_prices[code][0]
            pt = aligned_prices[code][t]
            ratio = (pt / p0) if p0 > 0 else 1.0
            portfolio_mult += w * ratio
        val_t = round(capital * portfolio_mult, 2)
        equity_curve.append(val_t)
        normalized_curve.append(round(portfolio_mult * 100.0, 2))

    final_val = equity_curve[-1]
    profit_pln = round(final_val - capital, 2)
    roi_pct = round(((final_val - capital) / capital) * 100.0, 2) if capital > 0 else 0.0

    # Dzienne stopy zwrotu -> Odchylenie standardowe (wskaźnik ryzyka inwestycji)
    daily_returns = []
    for t in range(1, len(equity_curve)):
        prev_v = equity_curve[t - 1]
        if prev_v > 0:
            daily_returns.append((equity_curve[t] - prev_v) / prev_v)

    if len(daily_returns) > 1:
        mean_r = sum(daily_returns) / len(daily_returns)
        var_r = sum((r - mean_r) ** 2 for r in daily_returns) / (len(daily_returns) - 1)
        daily_std = math.sqrt(var_r)
        # Odchylenie standardowe za cały okres + zannualizowane (252 sesje NBP w roku)
        period_volatility_pct = round(daily_std * math.sqrt(len(daily_returns)) * 100.0, 2)
        annual_volatility_pct = round(daily_std * math.sqrt(252) * 100.0, 2)
    else:
        period_volatility_pct = 0.0
        annual_volatility_pct = 0.0

    # Maksymalne obsunięcie kapitału (Max Drawdown %)
    peak = equity_curve[0]
    max_dd = 0.0
    for v in equity_curve:
        if v > peak:
            peak = v
        dd = ((peak - v) / peak) * 100.0 if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd
    max_dd_pct = round(max_dd, 2)

    # Wkład poszczególnych aktywów w wynik końcowy (PLN i %)
    asset_breakdown = []
    for code in ["XAU", "CHF", "EUR", "USD", "GBP", "PLN"]:
        w_pct = getattr(strategy, f"w_{code.lower()}")
        if w_pct > 0:
            p0 = aligned_prices[code][0]
            p1 = aligned_prices[code][-1]
            asset_roi = round(((p1 - p0) / p0) * 100.0, 2) if p0 > 0 else 0.0
            invested_part = capital * (w_pct / 100.0)
            end_part = round(invested_part * (1.0 + asset_roi / 100.0), 2)
            gain_part = round(end_part - invested_part, 2)
            asset_breakdown.append(
                {
                    "code": code,
                    "name": ASSETS_META[code]["name"],
                    "short": ASSETS_META[code]["short"],
                    "color": ASSETS_META[code]["color"],
                    "weight": w_pct,
                    "start_price": round(p0, 4 if code != "XAU" else 2),
                    "end_price": round(p1, 4 if code != "XAU" else 2),
                    "asset_roi": asset_roi,
                    "end_value_pln": end_part,
                    "gain_pln": gain_part,
                }
            )

    # Ocena profilu ryzyka na podstawie rocznego odchylenia standardowego
    if annual_volatility_pct < 4.5:
        risk_label = "Niskie ryzyko (Defensywny)"
        risk_badge = "success"
    elif annual_volatility_pct < 9.5:
        risk_label = "Umiarkowane ryzyko (Zrównoważony)"
        risk_badge = "warning"
    else:
        risk_label = "Podwyższone ryzyko (Dynamiczny)"
        risk_badge = "danger"

    return {
        "strategy": strategy,
        "color": STRATEGY_COLORS[idx % len(STRATEGY_COLORS)],
        "start_date": start_d,
        "end_date": end_d,
        "sessions_count": len(sorted_dates),
        "dates": sorted_dates,
        "equity_curve": equity_curve,
        "normalized_curve": normalized_curve,
        "final_value_pln": final_val,
        "profit_pln": profit_pln,
        "roi_pct": roi_pct,
        "period_volatility_pct": period_volatility_pct,
        "annual_volatility_pct": annual_volatility_pct,
        "max_dd_pct": max_dd_pct,
        "risk_label": risk_label,
        "risk_badge": risk_badge,
        "asset_breakdown": asset_breakdown,
        "is_live": any_live,
    }


# ==============================================================================
# POMOCNICZE FUNKCJE, AUTORYZACJA I DANE STARTOWE
# ==============================================================================


def login_required(view_func):
    @wraps(view_func)
    def wrapped_view(*args, **kwargs):
        if "user_id" not in session:
            flash("Zaloguj się, aby uruchomić symulator portfela.", "warning")
            return redirect(url_for("login"))
        return view_func(*args, **kwargs)
    return wrapped_view


def get_current_user() -> User | None:
    uid = session.get("user_id")
    return db.session.get(User, uid) if uid else None


def seed_demo_data() -> None:
    """Tworzy konto demonstracyjne z 3 gotowymi strategiami kryzysowymi na prawdziwych danych NBP."""
    if User.query.filter_by(username="student").first():
        return

    demo_user = User(
        username="student",
        password_hash=generate_password_hash("haslo123"),
    )
    db.session.add(demo_user)
    db.session.flush()

    end_d = date.today().strftime("%Y-%m-%d")
    start_6m = (date.today() - timedelta(days=180)).strftime("%Y-%m-%d")

    strategies = [
        PortfolioStrategy(
            user_id=demo_user.id,
            name="Twierdza Kryzysowa (Złoto + CHF + EUR)",
            initial_capital=10000.0,
            start_date=start_6m,
            end_date=end_d,
            w_xau=50,
            w_chf=30,
            w_eur=20,
            w_usd=0,
            w_gbp=0,
            w_pln=0,
            notes="Klasyczny portfel obronny na czas niepewności inflacyjnej i geopolitycznej",
        ),
        PortfolioStrategy(
            user_id=demo_user.id,
            name="Czysty Kruszec (100% Złoto NBP)",
            initial_capital=10000.0,
            start_date=start_6m,
            end_date=end_d,
            w_xau=100,
            w_chf=0,
            w_eur=0,
            w_usd=0,
            w_gbp=0,
            w_pln=0,
            notes="Maksymalna ekspozycja na złoto wyceniane w PLN wg NBP",
        ),
        PortfolioStrategy(
            user_id=demo_user.id,
            name="Koszyk Walutowy G4 (CHF / USD / EUR / GBP)",
            initial_capital=10000.0,
            start_date=start_6m,
            end_date=end_d,
            w_xau=0,
            w_chf=35,
            w_eur=25,
            w_usd=25,
            w_gbp=15,
            w_pln=0,
            notes="Dywersyfikacja między cztery główne waluty rezerwowe świata",
        ),
    ]
    for st in strategies:
        db.session.add(st)

    db.session.commit()


# ==============================================================================
# PWA: MANIFEST I SERVICE WORKER
# ==============================================================================


@app.route("/manifest.json")
def manifest():
    return send_from_directory("static", "manifest.json", mimetype="application/manifest+json")


@app.route("/sw.js")
def service_worker():
    return send_from_directory("static", "sw.js", mimetype="application/javascript")


# ==============================================================================
# ROUTING: LOGOWANIE I REJESTRACJA
# ==============================================================================


@app.route("/login", methods=["GET", "POST"])
def login():
    if "user_id" in session:
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = User.query.filter_by(username=username).first()

        if user and check_password_hash(user.password_hash, password):
            session["user_id"] = user.id
            session["username"] = user.username
            flash(f"Zalogowano do AurumVault BI jako {user.username}.", "success")
            return redirect(url_for("dashboard"))
        flash("Nieprawidłowy login lub hasło.", "danger")

    return render_template("login.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    if "user_id" in session:
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")

        if len(username) < 3 or len(password) < 4:
            flash("Login musi mieć min. 3 znaki, a hasło min. 4 znaki.", "warning")
        elif password != confirm:
            flash("Hasła nie są identyczne.", "danger")
        elif User.query.filter_by(username=username).first():
            flash("Taki użytkownik już istnieje.", "danger")
        else:
            new_user = User(username=username, password_hash=generate_password_hash(password))
            db.session.add(new_user)
            db.session.commit()
            flash("Konto utworzone! Zaloguj się, aby układać własne portfele.", "success")
            return redirect(url_for("login"))

    return render_template("register.html")


@app.route("/logout")
def logout():
    session.clear()
    flash("Wylogowano pomyślnie.", "info")
    return redirect(url_for("login"))


# ==============================================================================
# ROUTING: EKRAN GŁÓWNY — KONSTRUKTOR PORTFELA I SYMULATOR KRYZYSOWY
# ==============================================================================


@app.route("/", methods=["GET", "POST"])
@login_required
def dashboard():
    user = get_current_user()

    if request.method == "POST":
        name = request.form.get("name", "").strip() or "Mój Portfel Kryzysowy"
        notes = request.form.get("notes", "").strip()[:250]

        try:
            capital = max(100.0, min(100_000_000.0, float(request.form.get("initial_capital", 10000))))
        except ValueError:
            capital = 10000.0

        # Obsługa szybkiego wyboru miesięcy (1M, 3M, 6M, 12M) lub własnych dat
        period_preset = request.form.get("period_preset", "6M")
        today_str = date.today().strftime("%Y-%m-%d")
        if period_preset == "1M":
            start_raw = (date.today() - timedelta(days=30)).strftime("%Y-%m-%d")
            end_raw = today_str
        elif period_preset == "3M":
            start_raw = (date.today() - timedelta(days=90)).strftime("%Y-%m-%d")
            end_raw = today_str
        elif period_preset == "6M":
            start_raw = (date.today() - timedelta(days=180)).strftime("%Y-%m-%d")
            end_raw = today_str
        elif period_preset == "12M":
            start_raw = (date.today() - timedelta(days=360)).strftime("%Y-%m-%d")
            end_raw = today_str
        else:
            start_raw = request.form.get("start_date", (date.today() - timedelta(days=180)).strftime("%Y-%m-%d"))
            end_raw = request.form.get("end_date", today_str)

        start_d, end_d = normalize_date_window(start_raw, end_raw)

        # Pobranie wag i normalizacja do dokładnie 100%
        raw_w = {}
        for code in ["xau", "chf", "eur", "usd", "gbp", "pln"]:
            try:
                raw_w[code] = max(0, min(100, int(request.form.get(f"w_{code}", 0))))
            except ValueError:
                raw_w[code] = 0

        total_w = sum(raw_w.values())
        if total_w == 0:
            raw_w["xau"] = 100
        elif total_w != 100:
            scaled = {k: round((v / total_w) * 100) for k, v in raw_w.items()}
            diff = 100 - sum(scaled.values())
            max_k = max(scaled, key=lambda k: scaled[k])
            scaled[max_k] += diff
            raw_w = scaled

        new_strat = PortfolioStrategy(
            user_id=user.id,
            name=name,
            initial_capital=capital,
            start_date=start_d,
            end_date=end_d,
            w_xau=raw_w["xau"],
            w_chf=raw_w["chf"],
            w_eur=raw_w["eur"],
            w_usd=raw_w["usd"],
            w_gbp=raw_w["gbp"],
            w_pln=raw_w["pln"],
            notes=notes,
        )
        db.session.add(new_strat)
        db.session.commit()

        sim_res = simulate_portfolio(new_strat)
        db.session.add(
            SimulationHistory(
                user_id=user.id,
                strategy_name=new_strat.name,
                period_label=f"{start_d} → {end_d}",
                final_value_pln=sim_res["final_value_pln"],
                roi_pct=sim_res["roi_pct"],
                volatility_pct=sim_res["annual_volatility_pct"],
            )
        )
        db.session.commit()

        flash(
            f"Przesymulowano portfel „{new_strat.name}”: ROI {'+' if sim_res['roi_pct'] >= 0 else ''}{sim_res['roi_pct']}% ({sim_res['final_value_pln']:,.2f} zł).",
            "success",
        )
        return redirect(url_for("dashboard"))

    spots, spot_live = fetch_latest_spot_prices()
    user_strategies = PortfolioStrategy.query.filter_by(user_id=user.id).order_by(PortfolioStrategy.id.desc()).all()

    simulations = [simulate_portfolio(st, idx) for idx, st in enumerate(user_strategies)]
    any_sim_live = any(s["is_live"] for s in simulations) or spot_live

    # Wybór aktywnej strategii do szczegółowego podglądu (pierwsza z listy lub wybrana parametrem ?active=id)
    active_id = request.args.get("active", type=int)
    active_sim = None
    if simulations:
        active_sim = next((s for s in simulations if s["strategy"].id == active_id), simulations[0])

    # Najlepszy zwrot i najniższe ryzyko wśród strategii użytkownika
    best_roi_sim = max(simulations, key=lambda x: x["roi_pct"]) if simulations else None
    lowest_risk_sim = min(simulations, key=lambda x: x["annual_volatility_pct"]) if simulations else None

    default_end = date.today().strftime("%Y-%m-%d")
    default_start = (date.today() - timedelta(days=180)).strftime("%Y-%m-%d")

    return render_template(
        "dashboard.html",
        user=user,
        spots=spots,
        is_live=any_sim_live,
        simulations=simulations,
        active_sim=active_sim,
        best_roi_sim=best_roi_sim,
        lowest_risk_sim=lowest_risk_sim,
        assets_meta=ASSETS_META,
        default_start=default_start,
        default_end=default_end,
    )


@app.route("/strategy/delete/<int:strategy_id>", methods=["POST"])
@login_required
def delete_strategy(strategy_id: int):
    user = get_current_user()
    st = PortfolioStrategy.query.filter_by(id=strategy_id, user_id=user.id).first_or_404()
    db.session.delete(st)
    db.session.commit()
    flash(f"Usunięto strategię: {st.name}", "info")
    return redirect(url_for("dashboard"))


# ==============================================================================
# ROUTING: PORÓWNYWARKA RYZYKA (ODCHYLENIE STD. VS ROI) I EKSPORT CSV
# ==============================================================================


@app.route("/comparison")
@login_required
def comparison():
    user = get_current_user()
    user_strategies = PortfolioStrategy.query.filter_by(user_id=user.id).order_by(PortfolioStrategy.id.desc()).all()
    simulations = [simulate_portfolio(st, idx) for idx, st in enumerate(user_strategies)]

    # Sortowanie rankingu po ROI malejąco
    ranked = sorted(simulations, key=lambda x: x["roi_pct"], reverse=True)

    chart_names = [s["strategy"].name for s in ranked]
    chart_rois = [s["roi_pct"] for s in ranked]
    chart_vols = [s["annual_volatility_pct"] for s in ranked]
    chart_dds = [s["max_dd_pct"] for s in ranked]

    return render_template(
        "comparison.html",
        user=user,
        ranked=ranked,
        chart_names=chart_names,
        chart_rois=chart_rois,
        chart_vols=chart_vols,
        chart_dds=chart_dds,
    )


@app.route("/market")
@login_required
def market():
    """Notowania surowcowe i walutowe NBP (Złoto 1g + USD, EUR, CHF, GBP) z ostatnich 6 miesięcy."""
    user = get_current_user()
    end_d = date.today().strftime("%Y-%m-%d")
    start_d = (date.today() - timedelta(days=180)).strftime("%Y-%m-%d")

    gold_series, gold_live = fetch_nbp_series("XAU", start_d, end_d)
    gold_dates = sorted(gold_series.keys())
    gold_prices = [gold_series[d] for d in gold_dates]

    spots, fx_live = fetch_latest_spot_prices()

    return render_template(
        "market.html",
        user=user,
        spots=spots,
        is_live=(gold_live or fx_live),
        gold_dates=gold_dates,
        gold_prices=gold_prices,
    )


@app.route("/export/csv")
@login_required
def export_csv():
    user = get_current_user()
    user_strategies = PortfolioStrategy.query.filter_by(user_id=user.id).all()
    simulations = [simulate_portfolio(st, idx) for idx, st in enumerate(user_strategies)]

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow(
        [
            "Nazwa_Strategii",
            "Okres_Od",
            "Okres_Do",
            "Sesje_NBP",
            "Kapital_Poczatkowy_PLN",
            "Wartosc_Koncowa_PLN",
            "Zysk_Strata_PLN",
            "ROI_Procent",
            "Odchylenie_Std_Roczne_Procent",
            "Max_Drawdown_Procent",
            "Udzial_Zloto_XAU",
            "Udzial_CHF",
            "Udzial_EUR",
            "Udzial_USD",
            "Udzial_GBP",
            "Udzial_PLN",
        ]
    )

    for s in simulations:
        st = s["strategy"]
        writer.writerow(
            [
                st.name,
                s["start_date"],
                s["end_date"],
                s["sessions_count"],
                st.initial_capital,
                s["final_value_pln"],
                s["profit_pln"],
                s["roi_pct"],
                s["annual_volatility_pct"],
                s["max_dd_pct"],
                st.w_xau,
                st.w_chf,
                st.w_eur,
                st.w_usd,
                st.w_gbp,
                st.w_pln,
            ]
        )

    return Response(
        output.getvalue().encode("utf-8-sig"),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=raport_portfel_kryzysowy_nbp.csv"},
    )


with app.app_context():
    db.create_all()
    seed_demo_data()


if __name__ == "__main__":
    app.run(debug=True)
