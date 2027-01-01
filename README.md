# Caeldun Ship Tracker 1.0

Samostatný Python tracker pro **veřejný web oficiální Dynmapy Settlers III**. Nepoužívá Settlers Atlas, herního klienta, přihlášení do hry ani skryté souřadnice hráčů.

## 1. Ověřený zdroj

- Mapa: https://play.settlers-mc.org/
- Veřejný feed používaný přímo mapou: https://play.settlers-mc.org/settlers/ships.json
- Zdrojová stránka mapy načítá komponentu `js/settlersmap.js`, která používá tento feed.
- V ověřeném feedu je verze `v: 1` a interval `every: 10000` ms (10 sekund). Tracker standardně čte jednou za 60 sekund. Minimum je 30 sekund, aby veřejnou mapu zbytečně nezatěžoval.

## 2. Instalace a připojení

Potřebuješ Python 3.10+; žádné další balíčky se neinstalují. Rozbal ZIP a otevři terminál v jeho složce.

```sh
python ship_tracker.py --check
python ship_tracker.py --list-guilds
```

Na některých systémech použij `python3`, případně ve Windows `py` místo `python`.

V `config.json` vyplň přesné názvy guild (bez ohledu na velikost písmen). Příklad používá fiktivní jména:

```json
{
  "guilds": ["Example Guild A", "Example Guild B"],
  "ports": []
}
```

Prázdný seznam je úmyslná ochrana: živé sledování nezačne, dokud nenastavíš alespoň jednu guildu. Lze také zadat guildy přímo při spuštění, například `python ship_tracker.py --guild "Example Guild A" --guild "Example Guild B"`.

## 3. Discord

Ve vlastním Discordu přejdi do nastavení cílového textového kanálu → **Integrations → Webhooks** a vytvoř webhook. Webhook URL neposílej do veřejného chatu ani do repozitáře. Ulož ji jako proměnnou prostředí `DISCORD_WEBHOOK_URL`.

Windows PowerShell (platí pro otevřený terminál):

```powershell
$env:DISCORD_WEBHOOK_URL = 'SEM_VLOŽ_SVŮJ_WEBHOOK'
python ship_tracker.py
```

Linux / macOS:

```sh
export DISCORD_WEBHOOK_URL='SEM_VLOŽ_SVŮJ_WEBHOOK'
python3 ship_tracker.py
```

Bez webhooku program funguje také, pouze nepíše na Discord. Události vypisuje na standardní výstup a ukládá do SQLite.

## 4. Provoz

```sh
python ship_tracker.py                     # nepřetržité sledování (60 s)
python ship_tracker.py --interval 30       # volitelné rychlejší sledování
python ship_tracker.py --once              # jedna kontrola pro plánovač úloh
python ship_tracker.py --history           # historie (JSON po řádcích)
python -m unittest -v                      # automatické testy
```

Při prvním spuštění se uloží výchozí stav. U lodí, které už jsou na moři, není znám přesný okamžik vyplutí, proto se nezasílá falešný `DEPARTED`.

Bot sleduje stabilní ID, ne jméno (dvě lodě mohou mít stejné jméno). SQLite soubor `ship_tracker.sqlite3` udržuj na persistentním disku mezi spuštěními. Pro běh 24/7 je nutné provozovat proces na stále běžícím počítači nebo serveru. `--once` lze použít i v externím plánovači; přesné sledování po 60 s nedává smysl tam, kde plánovač běží pouze každých 5 minut.

| Událost | Detekce |
|---|---|
| `DEPARTED` | Kotva uvolněna: `MOORED` → `SAILING` / `STOPPED`. |
| `STOPPED` | Loď je na moři, rychlost klesla pod 0,05 bloku/s. |
| `RESUMED` | Zastavená loď na moři se opět pohybuje. |
| `MOORED` | Loď zakotvila. |

Pravidla stavu odpovídají údajům ve veřejné kartě Dynmapy (`s`, `v`). Každá událost nese aktuální souřadnice, guildu, typ, příznak war/trade, rychlost, směr, stav a odkaz na oficiální mapu. Při vyplutí se uloží poslední známé místo před uvolněním kotvy, při zakotvení se doplní místo a případně území guildy, na kterém loď stojí. Vzdálenost v hlášení je přímá vzdálenost mezi výchozím a koncovým bodem, nikoliv skutečná délka trajektorie.

Volitelně lze do `ports` v `config.json` zadat ručně ověřené oblasti, které se mají pojmenovávat. Pouze ilustrační příklad, souřadnice nejsou z reálného přístavu:

```json
{
  "guilds": ["Example Guild"],
  "ports": [
    {"name": "Example Port", "world": "Caeldun", "x": 100, "z": 200, "radius": 150}
  ]
}
```

Název takového přístavu se zobrazí pouze uvnitř zadaného poloměru a je výslovně označen jako přibližné určení. Bez ověřených souřadnic se zobrazí veřejně dostupné území, nebo jen souřadnice.

## 5. Co je a není ověřeno

- Ověřen živý veřejný JSON na oficiální doméně; `--check` úspěšně načetl aktuální snímek.
- Osm automatických testů pokrývá vyplutí, zastavení, obnovení plavby, zakotvení, filtr guild, restart, výpadek/chybějící údaje, duplicitní a staré snímky a uložený frontový záznam Discordu.
- Skutečné odeslání do konkrétního Discord kanálu ještě není testováno, protože URL webhooku nebyla zadána.
- Tracker neběží na pozadí automaticky. Musíš ho spustit na svém hostingu/počítači.
- Čas události je čas snímku mapy. Událost se stala mezi posledním snímkem a aktuálním; rychlé vyplutí a zakotvení mezi kontrolami mohou uniknout.
- Zmizení lodi ze zdroje není interpretováno jako zakotvení ani potopení. Při chybě zdroje zůstává stav zachován a interval se zvětší. Při změně seznamu guild se resetuje pouze výchozí stav; historie zůstává.
- Discord odeslání se při chybě opakuje z fronty. Pokud Discord přijme zprávu, ale odpověď se ztratí před uložením potvrzení, může se výjimečně duplikovat. ID události v patičce pomáhá kopii poznat.
- Respektuj potvrzené podmínky administrátorů a nepoužívej žádné neveřejné nebo skryté informace. Tracker je navržen výhradně pro čtení veřejného lodního feedu.
