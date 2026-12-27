# AurumVault BI — Symulator Portfela Kryzysowego (Złoto i Waluty NBP)

Aplikacja webowa typu Business Intelligence (PWA) pobierająca w czasie rzeczywistym notowania **cen złota (`api.nbp.pl/api/cenyzlota`)** oraz **kursów walut obcych (`CHF`, `EUR`, `USD`, `GBP`)** z Narodowego Banku Polskiego.

## Funkcjonalności
1. **Konstruktor portfela kryzysowego (100% bilansowanie wag)** — inwestor wybiera kapitał w PLN, zakres miesięcy i rozkłada wagi na złoto oraz waluty rezerwowe (suwaki automatycznie pilnują sumy 100%).
2. **Symulacja historyczna na rzeczywistych danych NBP** — aplikacja przelicza dzień po dniu wartość portfela, zysk/stratę w PLN, **stopę zwrotu (ROI %)**, **odchylenie standardowe (wskaźnik ryzyka inwestycji)** oraz **Max Drawdown (%)**.
3. **Porównywarka strategii i eksport CSV** — zestawienie wielu portfeli na wspólnych wykresach oraz pobranie gotowego raportu CSV do Excela.

## Uruchomienie
1. `pip install -r requirements.txt`
2. `python app.py`
3. Otwórz `http://127.0.0.1:5000` (konto pokazowe: `student` / `haslo123`).
