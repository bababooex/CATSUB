"""One small UI layer with three interchangeable backends.

Everything the menus need goes through this module, so the CLI never talks to a
terminal directly:

  - ``whiptail``/``dialog`` - the classic dialog boxes (nice in Termux, `pkg
    install whiptail``), used automatically when the binary exists,
  - ``curses`` - pure Python full-screen menus and input boxes, always available
    with the standard library, so a graphical menu works even without whiptail,
  - ``plain`` - line based prompts, for pipes, logs and ``--no-ui``.

Pick one explicitly with ``CATSUB_UI=whiptail|curses|plain``; otherwise
autodetection runs once and caches the result. Every function returns ``None``
when the user cancels (ESC / Cancel / Ctrl-C), which callers treat as "back".
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from typing import List, Optional, Sequence, Tuple

WHIPTAIL = ("whiptail", "dialog")


# ------------------------------- backend choice ------------------------------

_backend: Optional[str] = None
_curses_broken = False
_CURSES_FAILED = object()


def _which(names: Sequence[str]) -> Optional[str]:
    for name in names:
        path = shutil.which(name)
        if path:
            return path
    return None


def backend(name: Optional[str] = None) -> str:
    """Return (and cache) the backend to use."""
    global _backend
    wanted = (name or os.environ.get("CATSUB_UI") or "").strip().lower()
    # Anything that draws on the terminal needs a terminal: piped input or a
    # cron/systemd run gets the plain prompts no matter what was requested.
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return "plain"
    if wanted in ("whiptail", "dialog"):
        if shutil.which(wanted):
            return wanted
        return "curses" if (_curses_ok() and not _curses_broken) else "plain"
    if wanted == "curses":
        return "curses" if (_curses_ok() and not _curses_broken) else "plain"
    if wanted == "plain":
        return wanted
    if _backend is None:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            _backend = "plain"
        elif _which(WHIPTAIL):
            _backend = "whiptail"
        elif _curses_ok() and not _curses_broken:
            _backend = "curses"
        else:
            _backend = "plain"
    return _backend


def reset() -> None:
    """Forget the cached backend (used by tests)."""
    global _backend
    _backend = None


def _curses_ok() -> bool:
    try:
        import curses  # noqa: F401
    except Exception:
        return False
    return True


# --------------------------------- whiptail ---------------------------------
#
# whiptail/dialog draw on the terminal, so stdout has to stay attached to it.
# The answer comes back through a private file descriptor (--output-fd),
# which is what these two helpers set up.

def _wt_run(args: List[str]) -> Optional[Tuple[int, str]]:
    exe = _which((backend(),))
    if not exe:
        return None
    read_fd, write_fd = os.pipe()
    answer = ""
    try:
        proc = subprocess.run(
            [exe, *args, "--output-fd", str(write_fd)],
            pass_fds=(write_fd,),
            text=True,
        )
        os.close(write_fd)
        write_fd = -1
        with os.fdopen(read_fd, "r", encoding="utf-8", errors="replace") as handle:
            answer = handle.read()
    except OSError:
        return None
    finally:
        if write_fd >= 0:
            os.close(write_fd)
    return proc.returncode, answer.strip()


def _wt(args: List[str]) -> Optional[int]:
    """Run a box that has no answer; None when cancelled."""
    result = _wt_run(args)
    if result is None:
        return None
    code, _answer = result
    return code if code == 0 else None


def _wt_out(args: List[str]) -> Optional[str]:
    """Run a box and return the typed value; None when cancelled."""
    result = _wt_run(args)
    if result is None:
        return None
    code, answer = result
    return answer if code == 0 else None


# ---------------------------------- curses ----------------------------------

def _curses_call(func):
    import curses

    def wrapped(stdscr):
        try:
            curses.curs_set(0)
        except Exception:
            pass
        stdscr.keypad(True)
        try:
            return func(stdscr, curses)
        except KeyboardInterrupt:
            return None

    global _curses_broken
    try:
        return curses.wrapper(wrapped)
    except Exception:
        # No usable terminal after all (TERM unset, no tty, ...): remember it
        # and let the caller fall back to the plain prompts.
        _curses_broken = True
        return _CURSES_FAILED


def _curses_menu(title: str, text: str, items: Sequence[str], default: int) -> Optional[int]:
    def run(stdscr, curses):
        current = max(0, min(default, len(items) - 1))
        top = 0
        while True:
            stdscr.erase()
            height, width = stdscr.getmaxyx()
            header = f" {title} "
            stdscr.addnstr(0, 0, header.ljust(width - 1), width - 1, curses.A_REVERSE | curses.A_BOLD)
            row = 2
            for line in text.splitlines()[: max(0, height - 10)]:
                stdscr.addnstr(row, 2, line, width - 3)
                row += 1
            if row < height - 6:
                row += 1
            visible = max(1, height - row - 3)
            if current < top:
                top = current
            if current >= top + visible:
                top = current - visible + 1
            for offset in range(visible):
                index = top + offset
                if index >= len(items):
                    break
                label = f" {index + 1:>2}. {items[index]} "
                attr = curses.A_REVERSE if index == current else curses.A_NORMAL
                stdscr.addnstr(row + offset, 2, label.ljust(width - 5)[: width - 5],
                               width - 5, attr)
            stdscr.addnstr(height - 2, 2,
                           " arrows/PgUp/PgDn move   Enter select   q cancel ",
                           width - 3, curses.A_DIM)
            stdscr.refresh()
            key = stdscr.getch()
            if key in (curses.KEY_UP, ord("k")):
                current = (current - 1) % len(items)
            elif key in (curses.KEY_DOWN, ord("j")):
                current = (current + 1) % len(items)
            elif key == curses.KEY_PPAGE:
                current = max(0, current - visible)
            elif key == curses.KEY_NPAGE:
                current = min(len(items) - 1, current + visible)
            elif key in (curses.KEY_HOME, ord("g")):
                current = 0
            elif key in (curses.KEY_END, ord("G")):
                current = len(items) - 1
            elif key in (curses.KEY_ENTER, 10, 13):
                return current
            elif key in (ord("q"), 27):
                return None
            elif ord("1") <= key <= ord("9"):
                index = key - ord("1")
                if index < len(items):
                    return index
    return _curses_call(run)


def _curses_input(title: str, text: str, default: str) -> Optional[str]:
    import curses
    from curses.textpad import Textbox

    def run(stdscr, curses_mod):
        height, width = stdscr.getmaxyx()
        stdscr.erase()
        stdscr.addnstr(0, 0, f" {title} ".ljust(width - 1), width - 1,
                       curses_mod.A_REVERSE | curses_mod.A_BOLD)
        row = 2
        for line in text.splitlines()[: max(0, height - 8)]:
            stdscr.addnstr(row, 2, line, width - 3)
            row += 1
        stdscr.addnstr(row + 1, 2, "Enter to confirm, Esc to cancel", width - 3,
                       curses_mod.A_DIM)
        try:
            curses_mod.curs_set(1)
        except Exception:
            pass
        win = curses.newwin(1, max(10, width - 6), row, 4)
        win.keypad(True)
        if default:
            win.addstr(0, 0, default)
        box = Textbox(win)
        raw = box.edit()
        return raw.strip() or default

    return _curses_call(run)


# ---------------------------------- plain -----------------------------------

def _plain_menu(title: str, text: str, items: Sequence[str], default: int) -> Optional[int]:
    print()
    print(f"== {title} ==")
    for line in text.splitlines():
        print(f"   {line}")
    for index, item in enumerate(items, 1):
        mark = "*" if index - 1 == default else " "
        print(f" {mark}{index:>2}) {item}")
    while True:
        try:
            raw = input(f"Choice [{default + 1}]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        if not raw:
            return default
        if raw.lower() in ("q", "quit"):
            return None
        if raw.isdigit() and 1 <= int(raw) <= len(items):
            return int(raw) - 1
        print("   Invalid choice.")


def _plain_input(title: str, text: str, default: str) -> Optional[str]:
    print()
    print(f"== {title} ==")
    for line in text.splitlines():
        print(f"   {line}")
    try:
        raw = input(f"Value [{default}]: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    return raw or default


# --------------------------------- public API -------------------------------

def menu(title: str, items: Sequence[str], text: str = "", default: int = 0) -> Optional[int]:
    """Show a menu; returns the 0-based index or None when cancelled."""
    items = list(items)
    if not items:
        return None
    mode = backend()
    if mode in ("whiptail", "dialog"):
        args = ["--title", title, "--default-item", str(default),
                "--menu", text or "Choose:", "20", "78",
                str(min(len(items), 12))]
        for index, item in enumerate(items):
            args += [str(index), item]
        out = _wt_out(args)
        if out is None:
            return None
        try:
            return int(out.split()[0])
        except (ValueError, IndexError):
            return None
    if mode == "curses":
        result = _curses_menu(title, text, items, default)
        if result is not _CURSES_FAILED:
            return result
    return _plain_menu(title, text, items, default)


def ask(title: str, text: str = "", default: str = "") -> Optional[str]:
    """Free-text input; returns None when cancelled."""
    mode = backend()
    if mode in ("whiptail", "dialog"):
        args = ["--title", title, "--inputbox", text or title, "12", "78", default]
        return _wt_out(args)
    if mode == "curses":
        result = _curses_input(title, text, default)
        if result is not _CURSES_FAILED:
            return result
    return _plain_input(title, text, default)


def ask_int(title: str, text: str = "", default: int = 0,
            lo: Optional[int] = None, hi: Optional[int] = None) -> Optional[int]:
    """Integer input, re-asking until the value parses and is in range."""
    while True:
        raw = ask(title, text, str(default))
        if raw is None:
            return None
        try:
            value = int(str(raw).strip())
        except ValueError:
            msg("Invalid value", f"'{raw}' is not a whole number.")
            continue
        if lo is not None and value < lo:
            msg("Out of range", f"Minimum is {lo}.")
            continue
        if hi is not None and value > hi:
            msg("Out of range", f"Maximum is {hi}.")
            continue
        return value


def ask_float(title: str, text: str = "", default: float = 0.0) -> Optional[float]:
    while True:
        raw = ask(title, text, f"{default:g}")
        if raw is None:
            return None
        try:
            return float(str(raw).strip().replace(",", "."))
        except ValueError:
            msg("Invalid value", f"'{raw}' is not a number.")


def confirm(title: str, text: str = "", default: bool = True) -> bool:
    """Yes/no question; cancel counts as No."""
    mode = backend()
    if mode in ("whiptail", "dialog"):
        args = ["--title", title, "--yesno", text or title, "12", "78"]
        if not default:
            args.append("--defaultno")
        return _wt(args) is not None
    if mode == "curses":
        items = ["Yes", "No"]
        index = menu(title, items, text, 0 if default else 1)
        return index == 0
    print()
    print(f"== {title} ==")
    for line in text.splitlines():
        print(f"   {line}")
    try:
        raw = input(f"{'[Y/n]' if default else '[y/N]'} ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    if not raw:
        return default
    return raw in ("y", "yes", "a", "ano")


def msg(title: str, text: str = "") -> None:
    """Blocking information box."""
    mode = backend()
    if mode in ("whiptail", "dialog"):
        _wt(["--title", title, "--msgbox", text or title, "20", "78"])
        return
    if mode == "curses":
        if _curses_textbox_text(title, text) is not _CURSES_FAILED:
            return
    print()
    print(f"== {title} ==")
    for line in text.splitlines():
        print(f"   {line}")


def _curses_textbox_text(title: str, text: str) -> None:
    def run(stdscr, curses):
        stdscr.erase()
        height, width = stdscr.getmaxyx()
        stdscr.addnstr(0, 0, f" {title} ".ljust(width - 1), width - 1,
                       curses.A_REVERSE | curses.A_BOLD)
        row = 2
        for line in text.splitlines():
            if row >= height - 2:
                break
            stdscr.addnstr(row, 2, line, width - 3)
            row += 1
        stdscr.addnstr(height - 2, 2, " press any key ", width - 3, curses.A_DIM)
        stdscr.refresh()
        stdscr.getch()
    return _curses_call(run)


def textbox(title: str, path: str) -> None:
    """Show a file (captured hex, generated .sub)."""
    mode = backend()
    if mode in ("whiptail", "dialog"):
        if _wt(["--title", title, "--textbox", str(path), "22", "78"]) is not None:
            return
    if mode == "curses":
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                content = handle.read()
        except OSError as exc:
            msg("Cannot read file", str(exc))
            return
        if _curses_textbox_text(title, content[:4000]) is not _CURSES_FAILED:
            return
    print()
    print(f"== {title} ({path}) ==")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                print(f"   {line.rstrip()}")
    except OSError as exc:
        print(f"   Cannot read file: {exc}")


def progress(title: str, text: str, seconds: float) -> None:
    """Countdown for the rxraw window (a gauge on whiptail, dots otherwise)."""
    total = max(0.1, float(seconds))
    mode = backend()
    if mode in ("whiptail", "dialog"):
        exe = _which((mode,))
        if exe:
            try:
                proc = subprocess.Popen(
                    [exe, "--title", title, "--gauge", text or "Capturing...",
                     "10", "78", "0"],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, text=True,
                )
                start = time.time()
                while True:
                    done = time.time() - start
                    percent = min(100, int(done / total * 100))
                    proc.stdin.write(f"{percent}\n")
                    proc.stdin.flush()
                    if percent >= 100:
                        break
                    time.sleep(0.2)
                proc.stdin.write("100\n")
                proc.stdin.flush()
                proc.wait(timeout=5)
                return
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
    print(f"{title}: {text}")
    steps = 20
    for index in range(steps + 1):
        filled = "#" * index
        print(f"\r   [{filled:<{steps}}] {index * 100 // steps:3d}%", end="", flush=True)
        time.sleep(total / steps)
    print()
