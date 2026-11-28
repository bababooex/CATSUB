"""Tenká obálka nad sériovou linkou k cc1101-tool.

pyserial se importuje až tady a líně, aby parse.py a offline testy fungovaly
bez něj. Firmware čte příkazy ukončené novým řádkem (115200 baud) a odpovídá
textem; recraw blokuje, dokud nedetekuje signál.
"""

from __future__ import annotations

import sys
import time
from typing import Optional


class Radio:
    def __init__(self, port: str, baud: int = 115200, timeout: float = 0.3):
        try:
            import serial  # pyserial
        except ImportError as e:
            raise RuntimeError(
                f"pyserial není v tomto interpretu ({sys.executable}). "
                f"Nainstaluj ho pro něj: {sys.executable} -m pip install pyserial"
            ) from e
        self._serial = serial
        self.ser = serial.Serial(port, baud, timeout=timeout)
        # cc1101-tool se po otevření portu resetuje (DTR) — dej mu chvíli.
        time.sleep(2.0)
        self._drain()

    # ── nízká úroveň ──

    def _drain(self) -> str:
        """Přečte vše, co je právě na lince."""
        out = []
        while True:
            chunk = self.ser.read(4096)
            if not chunk:
                break
            out.append(chunk.decode("ascii", errors="replace"))
        return "".join(out)

    def cmd(self, line: str, settle: float = 0.15) -> str:
        """Pošle příkaz a vrátí krátkou odpověď (pro rychlé příkazy)."""
        self.ser.reset_input_buffer()
        # Jen LF, ne CRLF: firmware bere obojí jako konec řádku zvlášť, ale
        # "rxraw"/"recraw" po spuštění kontrolují Serial.available() jako
        # podmínku konce — zbylý druhý znak z CRLF by to spustilo okamžitě.
        self.ser.write((line + "\n").encode("ascii"))
        self.ser.flush()
        time.sleep(settle)
        return self._drain()

    def cmd_until_idle(self, line: str, idle_s: float = 0.6,
                       max_wait_s: float = 30.0) -> str:
        """Pošle příkaz a čte, dokud linka `idle_s` sekund mlčí, nebo do
        `max_wait_s`. Pro recraw (čeká na signál) a showraw (dlouhý výpis)."""
        self.ser.reset_input_buffer()
        # Jen LF, ne CRLF: firmware bere obojí jako konec řádku zvlášť, ale
        # "rxraw"/"recraw" po spuštění kontrolují Serial.available() jako
        # podmínku konce — zbylý druhý znak z CRLF by to spustilo okamžitě.
        self.ser.write((line + "\n").encode("ascii"))
        self.ser.flush()
        out = []
        start = time.time()
        last = start
        while True:
            chunk = self.ser.read(4096)
            now = time.time()
            if chunk:
                out.append(chunk.decode("ascii", errors="replace"))
                last = now
            else:
                if out and (now - last) >= idle_s:
                    break
                if (now - start) >= max_wait_s:
                    break
        return "".join(out)

    def cmd_until_marker(self, line: str, marker: str, max_wait_s: float = 30.0) -> str:
        """Pošle příkaz a čte, dokud se v odpovědi neobjeví `marker` (doslovný
        text), nebo do `max_wait_s`. Na rozdíl od `cmd_until_idle` nebere
        ticho jako „hotovo" — správné pro `recraw`, které po spuštění může
        dlouho (neurčitě) mlčet, než přijde skutečný spouštěč (stisk fobu);
        to ticho není konec příkazu, jen čekání."""
        self.ser.reset_input_buffer()
        # Jen LF, ne CRLF: firmware bere obojí jako konec řádku zvlášť, ale
        # "rxraw"/"recraw" po spuštění kontrolují Serial.available() jako
        # podmínku konce — zbylý druhý znak z CRLF by to spustilo okamžitě.
        self.ser.write((line + "\n").encode("ascii"))
        self.ser.flush()
        out = []
        start = time.time()
        while True:
            chunk = self.ser.read(4096)
            if chunk:
                out.append(chunk.decode("ascii", errors="replace"))
                if marker in "".join(out):
                    break
            if (time.time() - start) >= max_wait_s:
                break
        return "".join(out)

    def read_rxraw_for(self, arg: int, seconds: float) -> str:
        """Pošle `rxraw <arg>`, sbírá výstup `seconds` sekund BEZ přerušení
        (žádný trigger, žádná race condition s časováním stisku fobu), pak
        pošle stop znak (rxraw ukončí smyčku na `Serial.available()`, viz
        firmware) a dočte zbytek — hlášku a poslední rozpracovaný buffer."""
        self.ser.reset_input_buffer()
        self.ser.write(f"rxraw {arg}\n".encode("ascii"))  # jen LF, viz výše
        self.ser.flush()
        chunks = []
        start = time.time()
        while time.time() - start < seconds:
            data = self.ser.read(4096)
            if data:
                chunks.append(data.decode("ascii", errors="replace"))
        # Stop znak: firmware `rxraw` smyčku ukončuje na `while (!Serial.available())`.
        self.ser.write(b"\n")
        self.ser.flush()
        time.sleep(0.3)
        while True:
            data = self.ser.read(4096)
            if not data:
                break
            chunks.append(data.decode("ascii", errors="replace"))
        return "".join(chunks)

    def close(self) -> None:
        try:
            self.ser.close()
        except Exception:  # noqa: BLE001
            pass

    def __enter__(self) -> "Radio":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def open_radio(port: str, baud: int = 115200) -> Optional[Radio]:
    """Otevře rádio, nebo vrátí None a vypíše proč (bez pádu programu)."""
    try:
        return Radio(port, baud)
    except Exception as e:  # noqa: BLE001
        print(f"Nelze otevřít {port}: {e}")
        return None
