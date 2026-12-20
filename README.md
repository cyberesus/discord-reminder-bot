# Bot Discord do przypomnień o renderach

1. W [Discord Developer Portal](https://discord.com/developers/applications) utwórz aplikację i pobierz token w zakładce **Bot**.
2. W zakładce **Installation** skonfiguruj **Guild Install** z zakresami `bot` i `applications.commands`. Zaproś bota na serwer. Na kanale przypomnień potrzebuje uprawnień **Wyświetlanie kanału** i **Wysyłanie wiadomości**. Używa standardowych intentów.
3. Uruchom bota. Na serwerze Discord użyj `/render-kanal` i wybierz kanał tekstowy.
4. Otwórz `/render-panel`, kliknij **Dodaj przypomnienie**, wpisz nazwę i czas (np. `30m`, `2h`, `1d 6h`), a następnie wybierz od 1 do 25 osób. Zatwierdzenie wyboru uruchamia licznik. Obie komendy są domyślnie dostępne osobom z uprawnieniem **Zarządzanie serwerem**.

Każdy wpis ma własny licznik i wiadomość. Po upływie ustawionego czasu bot pinguje wybrane osoby i co godzinę zastępuje poprzedni ping tego wpisu. Każdy użytkownik z dostępem do wiadomości może kliknąć **Zrenderowano**. Bot podaje na kanale, kto ukończył render i jaka była jego nazwa, usuwa ping i odlicza od początku czas ustawiony w panelu. SQLite zachowuje konfigurację, liczniki i identyfikatory wiadomości po restarcie.

Aby trwale usunąć przypomnienie, użyj `/render-usun`, wybierz wpis z listy i uruchom komendę. Możesz wpisać fragment nazwy, żeby zawęzić listę. Bot zatrzyma licznik i usunie bieżący ping tego wpisu. Komenda wymaga domyślnie uprawnienia **Zarządzanie serwerem**.

## Uruchomienie na VPS z Linuksem

Skopiuj pliki do katalogu projektu. Wymagany jest Python 3.10 lub nowszy z modułem `venv`. Uruchom polecenia z katalogu projektu:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
umask 077
touch .env
nano .env
```

Wpisz do `.env` jedną linię z tokenem aplikacji:

```dotenv
DISCORD_TOKEN=wklej_tutaj_token
```

Do sprawdzenia działania w terminalu:

```bash
set -a
. ./.env
set +a
.venv/bin/python bot.py
```

Do pracy po wylogowaniu i restarcie VPS zapisz poniższy plik jako `/etc/systemd/system/render-bot.service`. Zmień użytkownika `renderbot` na istniejące konto, pod którym ma działać usługa, a `/opt/render-bot` na ścieżkę projektu. Konto usługi musi mieć dostęp do `.env` i możliwość zapisu w katalogu projektu, gdzie domyślnie powstaje `renders.sqlite3`.

```ini
[Unit]
Description=Discord render reminder bot
Wants=network-online.target
After=network-online.target

[Service]
User=renderbot
WorkingDirectory=/opt/render-bot
EnvironmentFile=/opt/render-bot/.env
ExecStart=/opt/render-bot/.venv/bin/python /opt/render-bot/bot.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Zakończ próbę w terminalu przed włączeniem usługi. Uruchamiaj jedną instancję bota na bazę danych.

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now render-bot
sudo journalctl -u render-bot -f
```
