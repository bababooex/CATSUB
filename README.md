# CATSUB

Překladová vrstva mezi **CC1101 + Arduino** (firmware [cc1101-tool](https://github.com/mcore1976/cc1101-tool), verze pro Arduino Nano) a nástrojem **KAT** přes formát Flipper `.sub`.

Nemění KAT ani firmware. Pracuje přes soubor: zachycený signál uložíš jako `.sub` a otevřeš v KAT přes `:load`; naopak `.sub` z KAT přehraješ přes CC1101. Běží i na telefonu v Termuxu.

## Co umí

- **Zachycení**: `recraw`/`showraw` → hex → pulzy → `.sub` (OOK i 2-FSK).
- **Zachycení přes `rxraw` (časové okno)**: žádný trigger, žádná race condition s časováním
  stisku. Sbírá hex po pevnou dobu, pak z (typicky víc) opakování vybere nejčastější
  délku rámce (nejspíš čistou, ne useknutou tiskem bufferu) — viz `parse.split_frames`.
- **Přehrání**: `.sub` → bity → `addraw`/`playraw` (OOK i 2-FSK).
- **Další rolling kód přes KAT**: zavolá `kat --decode` (ukáže typ signálu; když se nic
  nedekóduje, dál nejde) a `kat --emit-next` (vygeneruje další kód), pak ho přehraje.
  Volá se hotová binárka KAT — nereimplementuje se její logika.
- **Kalibrace rozlišení**: změří režii firmwaru z jednoho záchytu, který KAT dekóduje.
- **Adaptivní ladění**: po záchytu poradí, jestli zjemnit/zhrubnit krok.

## Struktura

| Soubor | Co dělá | HW |
|---|---|---|
| `parse.py` | čisté funkce (hex↔pulzy↔.sub↔bity), kalibrace | ne |
| `presets.py` | presety a frekvence sladěné s KAT | ne |
| `config.py` | konstanty + uložení do `catsub.json` | ne |
| `serialio.py` | sériová linka (pyserial, líný import) | ano |
| `capture.py` | zachycení | ano |
| `replay.py` | přehrání (plán je čistý/offline) | ano |
| `katcli.py` | volání binárky KAT (`--decode`, `--emit-next`) přes subprocess | ne* |
| `cli.py` | textové menu | — |
| `tests/test_parse.py` | offline testy jádra | ne |

## Spuštění

```bash
bash catsub/run.sh
```

nebo z kořene repozitáře:

```bash
python -m catsub.cli
```

Pro zachycení/přehrání je potřeba `pip install pyserial`. Jádro a testy běží bez něj.

## Offline testy (bez Arduina)

```bash
python catsub/tests/test_parse.py
```

## Co doladit na svém HW

Vše je v `config.py` (nebo v menu → Nastavení):

- `serial_port` — např. `/dev/ttyUSB0` (Termux/Linux), `COM3` (Windows).
- `buffer_bytes` — z tvého `#define RECORDINGBUFFERSIZE` (Nano: 1024 → 8192 vzorků).
- `overhead_us` — **změř** přes menu → Kalibrace (placeholder je 10 µs).
- `recraw_arg` / `playraw_step_us` — rozlišení; menší = jemnější.
- `kat_path` — `kat` (na PATH) nebo cesta k buildu (`target/release/kat`); potřeba pro volbu „Další kód (KAT)".
- `work_dir` — složka, kam se ukládají `.sub` (zachycené i vygenerované).

\* `katcli.py` sám hardware nepotřebuje, ale volá externí `kat` binárku.

## Meze (poctivě)

- **Rozlišení** = `recraw_arg + režie`. Hrubé OOK foby (pulzy ≥ ~300 µs) jsou v pohodě. Rychlé FSK auto-foby (half-bit ~13–65 µs, např. Kia V3–V7, Ford V1, Honda) jsou na hraně — nutno změřit, nemusí dekódovat.
- **Délka záznamu**: 8192 vzorků. Při jemném kroku ~120 ms — stačí na jeden rámec, ne na dlouhou sekvenci.
- **Frekvence**: jen pásma CC1101 (300–348 / 387–464 / 779–928 MHz). 195 a 372.4 MHz z tabulky KAT CC1101 neumí.
- **Vysílání** je skutečný RF přenos — používej jen tam, kde na to máš oprávnění.
