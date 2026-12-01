# Moon Bot

Discord-Bot, der die Athanor-Monde einer EVE-Corp trackt. Die Daten kommen ausschließlich über die SeAT-API, der Bot braucht keinen eigenen ESI-Login.

- **Status-Channel:** pro Athanor eine Nachricht, die jede Stunde (und sofort bei neuen Events) bearbeitet wird: Fortschrittsbalken, Ready-/Autofracture-Zeit, Fuel-Ampel, Ore-Zusammensetzung (bzw. „Last extraction“, wenn gerade nichts läuft).
- **Ping-Channel:** Wenn ein Mond poppt (Laser gefeuert oder Autofracture), kommt ein Ping mit zufälligem Spruch und Ore-Liste. Reaktionen: ⛏️ mine mit, 📣 kann FC, 🐋 bringt Boosts. Der Bot reagiert nicht selbst, damit die Zählung stimmt.

## Woher die Daten kommen


| Info | SeAT-Endpoint |
|---|---|
| Athanors, Fuel, Drill-Service | `/api/v2/corporation/structures/{corp}` |
| Extraction (Ready, Autofracture, Ore) und Pops | `/api/v2/character/notifications/{char}` (`MoonminingExtractionStarted`, `…Finished`, `…Cancelled`, `MoonminingLaserFired`, `MoonminingAutomaticFracture`) |
| Namen von Monden und Erzen | öffentliches ESI `/universe/names/` (ohne Login) |
| Extraction-Zeiten (nur mit SeAT-DB, siehe 3b) | Tabelle `corporation_industry_mining_extractions`, für die eigene Corp und die Vermieter-Corps |

Mit SeAT-DB kommen Start, Ready und Autofracture zusätzlich aus der Extraction-Tabelle. Damit stimmt der Status auch, wenn die `ExtractionStarted`-Notification fehlt. Erzmengen und Pops kommen weiter aus den Notifications. Die Tabelle füllt SeAT nur für Corps, bei denen ein eingetragener Charakter Director ist.

**Eigenheiten der SeAT-API:**
- Sie ignoriert `$filter` und liefert immer 15 Notifications pro Seite. Der Bot liest deshalb beim ersten Start alle Seiten, danach nur noch die neuesten.
- Bei `oreVolumeByType` gehen die Typ-IDs verloren, es bleibt nur eine Liste von Mengen. CCP sortiert diese Liste nach aufsteigender Typ-ID. Sobald ihr pro Mond einmal mit `/moons ores` angebt, welche Erze er hat, ordnet der Bot die Mengen richtig zu. Bis dahin steht dort „Ore #1, #2 …“.

Die SeAT-API hat keinen Extraction-Endpoint. Der Status wird deshalb aus den Notifications rekonstruiert. Monde, deren `ExtractionStarted` SeAT nie gesehen hat, stehen bis zur nächsten Extraction auf „No extraction data yet“.

**Voraussetzung:** Der Charakter in `NOTIFY_CHAR_IDS` muss Director oder Station Manager sein und in SeAT mit dem Notifications-Scope eingetragen sein.

## Setup

> **Secrets gehören nur in die `.env`.** Sie steht in `.gitignore` und darf nie committet werden.

### 1. Discord-Bot anlegen
1. <https://discord.com/developers/applications> → **New Application**
2. **Bot** → **Reset Token** → Token kopieren (für `DISCORD_TOKEN`). Es werden keine privilegierten Intents gebraucht.
3. **OAuth2 → URL Generator**: Scopes `bot` und `applications.commands`. Bot-Permissions: *View Channels, Send Messages, Embed Links, Read Message History, Add Reactions, Mention @everyone, @here and All Roles*
4. Generierte URL öffnen und den Bot auf euren Server einladen.

### 2. SeAT-API-Key
In SeAT unter **API Tokens** einen Key erstellen (für `SEAT_TOKEN`). Wenn SeAT eine IP-Whitelist verlangt, die IP des Docker-Hosts eintragen.

### 3. Holen und konfigurieren
Alles (Code, `.env`, Datenbank in `data/`) liegt in einem Verzeichnis, z. B. `~/moonbot`:
```bash
mkdir -p ~/moonbot && cd ~/moonbot
git clone https://github.com/Schlaibi/OPTM-Moon-Bot.git .   # der Punkt = in dieses Verzeichnis
mkdir -p data
cp .env.example .env    # alle Werte eintragen
id                      # uid/gid als PUID/PGID in die .env
```

### 3b. Optional: SeAT-Datenbank für Erznamen (empfohlen)
Die SeAT-API verliert die Erz-Typen, die SeAT-Datenbank hat sie noch. Läuft SeAT mit Docker auf demselben Server:
```bash
cp docker-compose.seatdb.yml docker-compose.override.yml
docker ps --format '{{.Names}}'                                            # DB-Container finden (mariadb/mysql)
docker inspect <db-container> --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}'
```
In die `.env`: `SEAT_NETWORK` (Netzwerk von oben), `SEAT_DB_HOST` (Name des DB-Containers) und Name, User und Passwort der Datenbank aus der `.env` von SeAT. Der Bot liest damit nur die Tabelle `character_notifications` (nur `SELECT`). Ohne DB fällt er auf die API zurück, dann müssen die Erze per `/moons ores` gesetzt werden.

### 4. Testlauf ohne Discord (empfohlen)
```bash
docker compose run --rm moonbot python -m moonbot.check
```
Zeigt alle Athanors und den erkannten Status. So seht ihr vor dem Go-live, ob der Key und die Daten passen.

### 5. Starten
```bash
docker compose up -d --build
docker compose logs -f
```

**Updates einspielen:**
```bash
git pull && docker compose up -d --build
```
Die Datenbank (Message-IDs, Ore-Konfiguration) liegt in `data/moonbot.db` und bleibt bei Updates erhalten. Zum Sichern einfach das Verzeichnis kopieren.

### 6. In Discord einrichten
```
/moons setup status_channel:#moons ping_channel:#moon-pops [ping_role:@Miners] [alert_channel:#moon-alerts]
```
Ohne `ping_role` wird mit `@here` gepingt. Die Befehle sehen nur Leute mit „Server verwalten“; das lässt sich unter *Servereinstellungen → Integrationen* anpassen.

| Befehl | Was er macht |
|---|---|
| `/moons setup` | Channels und Ping-Rolle festlegen, danach sofort alle Posts erzeugen |
| `/moons ores <athanor> <erze>` | Einmalig pro Mond: welche Erze er hat, z. B. `Sylvite, Scheelite, Sperrylite, Chromite` (Reihenfolge egal) |
| `/moons ping <athanor>` | Pop-Nachricht mit Ping für einen Mond mit offenem Belt nachträglich posten (💥 in der Auswahl = Belt offen) |
| `/moons add <athanor>` | Gemieteten Mond einer anderen Corp auf die Watchlist setzen |
| `/moons remove <athanor>` | Gemieteten Mond wieder entfernen (sein Status-Post verschwindet) |
| `/moons refresh` | Sofort neue Daten aus SeAT holen und alle Posts aktualisieren |
| `/moons fuelwarn <tage>` | Ab wann der Fuel-Status rot wird (gelb ab dem Doppelten). Standard: 7 |
| `/moons config` | Aktuelle Einstellungen anzeigen |
| `/moons testpop` | Vorschau einer Pop-Nachricht, nur für dich sichtbar, ohne Ping |

## Gemietete Monde
Für Monde, die ihr von einer anderen Corp mietet:
1. In der `.env` die Corp-ID des Vermieters bei `RENTED_CORP_IDS` eintragen und euren Mieter-Charakter zusätzlich bei `NOTIFY_CHAR_IDS` (kommagetrennt).
2. Bot neu starten, dann `/moons add` und den Mond aus der Liste wählen.
3. Endet die Miete: `/moons remove`.

Hat SeAT die Strukturen des Vermieters (euer Charakter hat dort Rollen), zeigt der Post auch den Fuel-Stand. Sonst kommen Status, Erze und Pops aus den Notifications des Mieter-Charakters, und beim Fuel steht „Unknown“. Hat SeAT die Extractions des Vermieters in der DB, stimmen die Zeiten auch ohne Notification. Solche Monde stehen dann auch in der Auswahl von `/moons add`. Pings gibt es nur für eigene und gemietete Monde auf der Watchlist, auch wenn der Charakter Notifications für weitere Monde des Vermieters bekommt.

## Verhalten
- **Erster Start:** Alle vorhandenen Notifications werden importiert, aber **nicht** gepingt. Danach liest der Bot nur noch die letzten 3 Tage. Ändert sich `NOTIFY_CHAR_IDS` (z. B. ein Mieter-Charakter kommt dazu), wird einmal wieder alles importiert.
- **Pings** gibt es nur für Pops, die jünger als `PING_MAX_AGE_H` (Standard 6 h) sind. War der Bot länger offline, kommt kein verspäteter Ping-Spam.
- **Doppelte Events** von mehreren Charakteren werden über Struktur, Typ und Minute zusammengelegt.
- **Gelöschte Status-Posts** werden beim nächsten Update neu erstellt. Wird ein Athanor entfernt, verschwindet auch sein Post.
- **Ein gesprengter Belt** gilt 48 h nach dem Pop als weg, danach steht der Mond auf „Idle“ mit der letzten Ore-Zusammensetzung.
- **Verzögerung:** ESI-Cache (~10 min) + SeAT-Abholintervall + `NOTIF_INTERVAL_MIN`.

- **Warnungen (Ping):** Fuel unter 2 Tagen (alle Monde mit bekanntem Fuel) und bei 🟣 R32 / 🟠 R64, wenn nach einem Pop oder Cancel seit über 4 h kein neuer Drill läuft. Jede Warnung kommt einmal pro Fall; die Fuel-Warnung wird erst nach dem Auftanken (≥ 3 Tage) wieder scharf, die Drill-Warnung sobald wieder gebohrt wird. Kanal: `alert_channel` aus `/moons setup`, sonst der Ping-Channel. Geprüft wird alle `NOTIF_INTERVAL_MIN` Minuten.
- **Mondklasse und Wert:** Jedes Erz bekommt seine Klasse (⚪ R4, 🟢 R8, 🔵 R16, 🟣 R32, 🟠 R64), der Mond die Klasse seines seltensten Erzes. Der Wert ist der Refine-Wert bei 100 % Ausbeute (Ausbeute aus der SDE-Tabelle `invTypeMaterials` in der SeAT-DB, Preise aus dem öffentlichen ESI-Durchschnitt, alle 6 h aktualisiert). Ohne SeAT-DB nimmt der Bot den Marktpreis des Roherzes, der ist bei Mond-Erz aber sehr ungenau.

Sprüche für die Pop-Nachricht stehen in `moonbot/messages.py`, einfach erweitern.

## Christmas Event
Leaderboards für 1.–24. Dezember (Mining, PvE, PvP, Industry), gelesen aus der SeAT-DB. **Braucht `SEAT_DB_HOST`.** Ein Spieler = ein SeAT-Account; er zählt, wenn sein Main in `CORP_ID` ist, alle registrierten Alts zählen mit. Regeln: `docs/superpowers/specs/2026-11-30-christmas-event-trackers-design.md`.

| Befehl | Wirkung |
|---|---|
| `/event setup channel:` | Event-Kanal setzen, Header + ein Post pro Kategorie |
| `/event refresh` | Sofort neu aus SeAT berechnen |
| `/event newbros enabled:` | Top 3 Newbros (< 20M SP) pro Kategorie bekommen zusätzlich ein Los |
| `/event window start: end:` | Zeitraum ändern (EVE-Zeit, `YYYY-MM-DD HH:MM`), Standard 01.12. 00:00 → 24.12. 11:00 |
| `/event freeze` | Letzte Berechnung, Stand einfrieren, Medaillen + Losliste posten (passiert sonst automatisch nach Ende) |
| `/event market station:` | Keepstar für die Market-Kategorie wählen (Liste aus SeAT) |
| `/event doctrine modules: ships:` | Doktrin-Listen laden: die zwei CSV-Exporte des Seeding-Tools (Module, Schiffe); ersetzt die jeweilige Liste |
| `/event draw prizes: seed:` | Verlosung live im aktuellen Kanal, Preise mit `;` getrennt (größter zuerst), ein Preis pro Spieler |

Aktualisiert wird einmal am Tag nach Downtime (ab 11:30 EVE). Schlägt eine Kategorie fehl, bleibt ihr letzter Stand stehen (roter Post). Die Ziehung ist mit Seed + Losliste nachprüfbar (`moonbot/event.py: draw`).

**Market:** zählt Verkaufsorders auf dem Keepstar für Typen auf der Doktrin-Liste, die im Event eingestellt (oder umgepreist) wurden: offen oder ausverkauft = alles, storniert/abgelaufen = nur der verkaufte Teil. Preis höchstens Jita × 1,5 oder Jita + 250k (Jita-Preise von Fuzzwork, sonst ESI-Durchschnitt). Gewichte: Modul/Rig 1, Drohne 0,5, Munition 1 pro 1.000, Rümpfe 3/5/8. Verkäufe an eigene Alts zählen nicht. Regeln: `docs/superpowers/specs/2026-12-01-christmas-event-market-design.md`.

**PvP:** SeAT bekommt von ESI nur Killmails, bei denen ein eigener Pilot den Final Blow hatte. Deshalb holt der Bot zusätzlich alle OPTM-Kills von zKillboard (öffentliche API, nur die Corp-ID wird gesendet, ~1 Anfrage pro Sekunde) und speichert die Killmails in der eigenen SQLite. Ist zKillboard nicht erreichbar, zählen die gespeicherten Killmails plus SeAT. Im Log steht nach jedem Refresh `zKillboard: N kills, M new killmails loaded`.

**SeAT-DB nur lesend:** Jede Verbindung setzt `SET SESSION TRANSACTION READ ONLY`, MariaDB lehnt damit jedes Schreiben ab, auch mit SeATs eigenem DB-User.

**Probelauf:** `/event window start:2026-11-01 00:00 end:2026-11-24 11:00`, `/event setup` in einem Testkanal, 2–3 Spieler mit SeAT vergleichen, dann `/event window start:2026-12-01 00:00 end:2026-12-24 11:00` und `/event setup` im echten Kanal. Für Market zusätzlich prüfen: `SELECT state, COUNT(*) FROM character_orders GROUP BY state` (es müssen auch `cancelled`/`expired` vorkommen, sonst läuft SeATs Order-History-Job nicht), der Keepstar erscheint in `/event market`, und `SELECT COUNT(*) FROM invMetaTypes` funktioniert.

## Entwicklung
```bash
pip install -r requirements.txt pytest
python -m pytest
```
