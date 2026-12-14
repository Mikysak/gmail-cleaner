# Runbook: Mail Cleaner

> Ověřeno 2026-11-26 na commitu `9288e21`, Windows 11 Pro, Docker 28.5.1 + Compose v2.40.0 (Docker Desktop), Python 3.11 v kontejneru, GPU NVIDIA RTX 4070 Laptop 8 GB.

## K čemu to je
Webová aplikace v Dockeru, která stáhne metadata všech mailů z jedné Gmail schránky (i 40k+), roztřídí je pravidly podle předmětu a odesílatele a zbytek lokálním modelem Mistral 7B. Pak umí maily štítkovat, archivovat nebo přesunout do Koše a vytvořit v Gmailu filtry pro odesílatele, kteří posílají jen spam. Je pro jednoho uživatele na vlastním počítači.

## Požadavky
- Docker Desktop s Compose v2 a podporou NVIDIA GPU (služba `mistral-vllm` rezervuje 1 GPU; ověřeno s 8 GB VRAM).
- Pro lokální Mistral volitelně služba `mistral-vllm` (profil `vllm`, image `vllm/vllm-openai`; spuštění `docker compose --profile vllm up -d`) a v `.env` nastavené `AI_PROVIDER=openai`, `AI_MODEL=mistral-7b`, `OPENAI_BASE_URL=http://mistral-vllm:8000/v1`, `OPENAI_API_KEY=local`.
- Model `mistralai/Mistral-7B-Instruct-v0.2` stažený v cache Hugging Face: `%USERPROFILE%\.cache\huggingface\hub\models--mistralai--Mistral-7B-Instruct-v0.2` se snapshotem `63a8b081895390a26e140280378bc85ec8bce07a`. Kontejner běží offline a nic nestahuje.
- Volné porty `8090` (aplikace) a `8091` (Mistral API).
- Google účet s Gmailem a projekt v [Google Cloud Console](https://console.cloud.google.com/) se zapnutým **Gmail API**.

## Instalace
Příkazy spouštěj v PowerShellu v kořeni projektu.

```powershell
docker compose config --quiet
```
Bez výstupu, návratový kód 0 (konfigurace je platná a cesta k modelu se složila z `USERPROFILE`).

```powershell
docker compose build mail-cleaner
```
Končí řádkem `mailcleaner-mail-cleaner  Built`.

### Google OAuth (jednorázově, ručně v Cloud Console)
1. **Google Auth Platform → Audience**: typ *External*, stav *Testing*, do **Test users** přidej Gmail, který budeš čistit. Do produkce nepřepínej (citlivé scopes by vyžadovaly ověření aplikace Googlem).
2. **Clients → Create client**: typ **Web application**, Authorized redirect URI `http://localhost:8090/auth/callback`.
3. Stáhni JSON klienta. Nahraješ ho v aplikaci (krok 1 průvodce) nebo ho ulož jako `data/credentials.json`.

Aplikace žádá dva scopes: `gmail.modify` (čtení, štítky, Koš) a `gmail.settings.basic` (jen pro Gmail filtry).

## Konfigurace
Hodnoty se berou v pořadí: `docker-compose.yml` → `.env` (volitelný, vzor `.env.example`) → `data/runtime_config.json` (ukládá formulář „AI klasifikátor & plánovač“ ve webu a má přednost).

| Proměnná / soubor | K čemu je | Výchozí hodnota | Povinná |
|---|---|---|---|
| `data/credentials.json` | OAuth klient z Google Cloud | — | ano |
| `data/token.json` | přihlášení ke Gmailu, vzniká po přihlášení ve webu | — | vzniká sama |
| `config/rules.yaml` | kategorie, akce a pravidla (první shoda vyhrává) | v repu | ano |
| `AI_PROVIDER` / `AI_MODEL` | `none`, `openai`, `gemini`, `ollama` / název modelu | `none` (nastav v `.env`) | ne |
| `OPENAI_BASE_URL` / `OPENAI_API_KEY` | endpoint modelu; pro lokální vLLM stačí libovolný neprázdný klíč | `http://mistral-vllm:8000/v1` / `local` | při `openai` |
| `GEMINI_API_KEY` | klíč z aistudio.google.com | prázdné | při `gemini` |
| `AI_BATCH_SIZE` | mailů na jeden dotaz na model | `10` | ne |
| `AI_CONCURRENCY` | souběžné dotazy (vLLM má `--max-num-seqs 4`) | `4` | ne |
| `AI_MAX_MESSAGES_PER_RUN` | strop mailů pro AI v jednom běhu | `10000` | ne |
| `AI_SENDER_CACHE` | jeden AI verdikt pro všechny maily odesílatele (ignoruje předmět) | `false` | ne |
| `GMAIL_QUOTA_UNITS_PER_MINUTE` | brzda Gmail API; limit Googlu je 6 000/uživatel/min, 1 mail = 20 jednotek | `5400` | ne |
| `AUTO_SYNC_CRON` | plánovač (sync + třídění + úklid) | `0 */6 * * *` | ne |
| `AUTO_CLEAN_ENABLED` | `true` = plánovač maže naostro, `false` = jen dry-run | `false`; **v `data/runtime_config.json` je teď `true`** | ne |
| `WEB_PORT` / `OAUTH_REDIRECT_URI` | port a callback; musí sedět s Cloud Console | `8090` / `http://localhost:8090/auth/callback` | ne |

Hodnoty tajemství (klíče, tokeny) do repa nepatří; `data/` a `.env` jsou v `.gitignore`.

## Spuštění
```powershell
docker compose up -d
```
Spustí `mail-cleaner` (s `--profile vllm` i `mail-cleaner-mistral-vllm`).

```powershell
Invoke-RestMethod http://localhost:8090/health
```
Vrátí `status: ok`.

```powershell
(Invoke-RestMethod http://localhost:8091/v1/models).data.id
```
Vrátí `mistral-7b`. Po (re)startu kontejneru se model načítá asi 3 minuty; do té doby spojení padá (viz Řešení problémů).

Pak otevři `http://localhost:8090` a projdi průvodce 1 → 6: credentials → Připojit Gmail → Kompletní sync → Roztřídit (Pravidla + AI) → Dry-Run náhled → Ostrý úklid. Karta „Gmail filtry pro nejhorší spamery“ potřebuje tlačítkem „Povolit filtry“ znovu přihlásit a ponechat zaškrtnuté oprávnění „Spravovat základní nastavení pošty“.

Logy:
```powershell
docker logs -f --tail 100 mail-cleaner
```
```powershell
docker logs -f --tail 100 mail-cleaner-mistral-vllm
```

### CLI (stejné operace bez webu)
```powershell
docker compose exec mail-cleaner python -m mail_cleaner.cli --help
```
Vypíše `usage: mail-cleaner [-h] {auth,sync,classify,analyze,clean,serve} ...`.

```powershell
docker compose exec mail-cleaner python -m mail_cleaner.cli analyze --limit 30
```
Vypíše největší odesílatele z lokální databáze (při prázdné databázi nic).

```powershell
docker compose exec mail-cleaner python -m mail_cleaner.cli clean
```
Dry-run: vypíše JSON s `"mode": "dry_run"` a počty; Gmail nemění.

Neověřené (vyžadují přihlášený Gmail nebo mění schránku):
```powershell
docker compose exec mail-cleaner python -m mail_cleaner.cli sync --full
```
`neověřeno` přes CLI (sync se ověřoval jen z webu); ~270 mailů/min kvůli kvótě Googlu.

```powershell
docker compose exec mail-cleaner python -m mail_cleaner.cli classify
```
`neověřeno` přes CLI (ověřeno z webu).

```powershell
docker compose exec mail-cleaner python -m mail_cleaner.cli clean --apply
```
`neověřeno` přes CLI, mění Gmail (přesouvá do Koše). Spouštěj až po dry-runu.

## Testy
Testy nejsou v image, připojují se jako volume:
```powershell
docker compose run --rm --no-deps -v "${PWD}/tests:/app/tests" --entrypoint pytest mail-cleaner -q /app/tests
```
Očekávaný výsledek: `30 passed, 1 warning` (varování je deprecation ve Starlette). Gmail API i modely jsou v testech mockované.

Po změně kódu nejdřív `docker compose build mail-cleaner`, jinak testy běží proti starému `src/` v image.

## Nasazení
Žádné vzdálené nasazení: aplikace běží lokálně. Nová verze se nasadí přestavěním a restartem jen aplikace (Mistral zůstane běžet):
```powershell
docker compose build mail-cleaner
```
```powershell
docker compose up -d --no-deps mail-cleaner
```
Restart přeruší běžící sync nebo třídění. Sync je přírůstkový a hotové AI verdikty se při dalším třídění znovu nepoužívají k dotazům, takže se práce neztrácí. Návrat k předchozí verzi: `git checkout <commit>` a stejné dva příkazy.

## Data a zálohy
| Kde | Co | Poznámka |
|---|---|---|
| `data/credentials.json`, `data/token.json` | přístup ke Gmailu | po smazání stačí znovu nahrát a přihlásit se |
| `data/mail_cleaner.db` | SQLite: metadata mailů, kategorie, historie běhů | dá se kdykoli znovu vytvořit syncem; ztratí se jen historie běhů |
| `data/runtime_config.json` | nastavení z webu | přednost před `.env` |
| `config/rules.yaml` | pravidla; tlačítka „Koš/Archiv/Chránit“ u odesílatelů sem zapisují | jediná ručně laděná data, zálohuj |
| Gmail Koš | smazané maily | Gmail je po 30 dnech smaže natrvalo |
| Gmail → Nastavení → Filtry a blokované adresy | filtry vytvořené aplikací | žijí v Gmailu nezávisle na aplikaci |

Záloha = kopie `config/rules.yaml` (a případně `data/`, když nechceš znovu syncovat). Úplné odpojení účtu: smazat `data/token.json`, `data/credentials.json`, `data/mail_cleaner.db` a odebrat aplikaci na myaccount.google.com → Zabezpečení → Aplikace třetích stran.

## Řešení problémů
| Příznak | Pravděpodobná příčina | Co udělat |
|---|---|---|
| Google: „Access blocked … has not completed the Google verification process“, `Error 403: access_denied` | účet není mezi Test users | Cloud Console → Audience → Test users → přidat Gmail |
| Port 8090 obsazený | jiná služba na portu | v compose změnit port i `WEB_PORT` a `OAUTH_REDIRECT_URI`, a stejnou URI v Cloud Console |
| Log: `Quota exceeded … 'Units per minute per user'`, `403 rateLimitExceeded` | limit Gmail API 6 000 jednotek/min | aplikace sama čeká a opakuje (`Gmail kvóta vyčerpána …, pauza Xs`); trvale snížit `GMAIL_QUOTA_UNITS_PER_MINUTE` |
| Sync stáhne jen ~50 mailů/min | starší verze throttlu | aktuální verze dělá ~270/min; ověř, že běží nový build |
| vLLM nenaběhne, chyba `UVA is not available` | V2 model runner ve WSL2/Dockeru | v compose musí zůstat `VLLM_USE_V2_MODEL_RUNNER=0` |
| `Invoke-RestMethod … 8091`: spojení neočekávaně ukončeno | Mistral se ještě načítá | počkat ~3 min po startu kontejneru |
| Log: `AI batch classification failed: … 400 Bad Request` | dotaz přes kontext 4 096 tokenů | dávky se samy dělí na poloviny; případně snížit `AI_BATCH_SIZE` |
| Log: `AI dávka N e-mailů selhala (Expecting value …), dělím na poloviny` ve velkém | model píše text kolem JSON | aktuální verze vynucuje `response_format: json_object`; ověř nový build |
| Log: `AI batch classification failed: timed out` | GPU nestíhá (≈25 tokenů/s celkem) | snížit `AI_CONCURRENCY` nebo `AI_BATCH_SIZE`; timeout je 180 s |
| Ve webu je ve výběru AI jiný provider, než je uložený | starší stránka z cache prohlížeče | Ctrl+F5 |
| Karta filtrů: „Chybí oprávnění pro filtry“ | token nemá `gmail.settings.basic` | „Povolit filtry (znovu připojit Gmail)“ a oprávnění nechat zaškrtnuté |
| Filtry míří do Koše, ne do Spamu; log `Invalid label SPAM in AddLabelIds` | Gmail API nedovolí filtr do Spamu | očekávané chování, aplikace použije Koš |
| Po 7 dnech přestane fungovat přihlášení | refresh token v režimu Testing platí 7 dní | ve webu znovu Připojit Gmail |

## Známá omezení
- Lokální vLLM s kvantizací bitsandbytes je ověřený jen s jedním konkrétním buildem image; s veřejným `vllm/vllm-openai` neověřeno. Jinak přepnout `AI_PROVIDER` na `ollama`/`gemini`/`none`.
- Rychlost je daná kvótou Googlu: ~270 mailů/min při syncu (43k ≈ 2,5 h). Zvýšit per-user limit nejde.
- Mistral 7B na 8 GB GPU zvládne ~70–200 mailů/min podle počtu různých předmětů; 6 z ~3 000 dotazů skončilo nezařazených.
- Google od 1. 4. 2027 zavádí pro Gmail API „Standard Tier“; dopad na tento projekt není ověřený.
- Filtry vytváří jen akci „Koš“; mazání filtrů aplikace neumí (dělá se v Gmailu).
- `README.md` je starší než runbook (např. dávky po 50, AI jen Gemini/OpenAI/Ollama); při rozporu platí runbook.
- Otevřená otázka: v `data/runtime_config.json` je `auto_clean_enabled: true`, takže plánovač každých 6 hodin uklízí naostro, jakmile bude připojený účet. Rozhodnout, jestli to tak má zůstat.

## Ruční poznámky
<!-- Tuto část píše člověk. Skill ji při aktualizaci nemění. -->
