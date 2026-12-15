"""One small UI layer with three interchangeable backends.

Everything the menus need goes through this module, so the CLI never talks to a
terminal directly:

  - ``whiptail``/``dialog`` - the classic dialog boxes (nice in Termux, `pkg
    install whiptail``), used automatically when the binary exists,
  - ``curses`` - pure Python full-screen menus, progress and input boxes, always
    available with the standard library, so a graphical menu works even without
    whiptail,
  - ``plain`` - line based prompts, for pipes, logs and ``--no-ui``.

Pick one explicitly with ``CATSUB_UI=whiptail|curses|plain``; otherwise
autodetection runs once and caches the result. Every function returns ``None``
when the user cancels (ESC / Cancel / Ctrl-C), which callers treat as "back".

Timing cues
-----------
`progress()` is not just a spinner: it takes a `lead_in` (a visible countdown
*and* the "hold the fob now" cue) and an `on_lead_end` callback that the caller
uses to start the recording at the very moment the countdown reaches zero. That
is what makes "press when I tell you" reliable: the UI owns the timing, the
capture only starts when the countdown says GO. It also stops the moment the
worker thread is finished (`done` event) instead of sleeping through the whole
window.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import textwrap
import time
from typing import Callable, List, Optional, Sequence, Tuple

WHIPTAIL = ("whiptail", "dialog")

# Default wording for the capture countdown.
CUE_PRESS = "PRESS AND HOLD THE FOB BUTTON NOW"


# ------------------------------- backend choice ------------------------------

_backend: Optional[str] = None
_curses_broken = False
_CURSES_FAILED = object()
_interactive: Optional[bool] = None


def _is_interactive() -> bool:
    global _interactive
    if _interactive is None:
        try:
            _interactive = bool(sys.stdin.isatty() and sys.stdout.isatty())
        except Exception:
            _interactive = False
    return _interactive


def _which(names: Sequence[str]) -> Optional[str]:
    for name in names:
        path = shutil.which(name)
        if path:
            return path
    return None


def _which_name(names: Sequence[str]) -> Optional[str]:
    """Like `_which`, but returns the matching name itself (e.g. "dialog"),
    not its path - whiptail and dialog take the same arguments, but the
    binary actually has to be invoked under its own name."""
    for name in names:
        if shutil.which(name):
            return name
    return None


def _curses_ok() -> bool:
    if _curses_broken:
        return False
    try:
        import curses
    except Exception:
        return False
    return hasattr(curses, "wrapper")


def backend(name: Optional[str] = None) -> str:
    """Return (and cache) the backend to use."""
    global _backend
    # Anything that draws on the terminal needs a terminal: piped input or a
    # cron/systemd run gets the plain prompts no matter what was requested.
    if not _is_interactive():
        return "plain"
    wanted = (name or os.environ.get("CATSUB_UI") or "").strip().lower()
    if wanted in ("whiptail", "dialog"):
        if shutil.which(wanted):
            return wanted
        return "curses" if _curses_ok() else "plain"
    if wanted == "curses":
        return "curses" if _curses_ok() else "plain"
    if wanted == "plain":
        return "plain"
    if _backend is None:
        found = _which_name(WHIPTAIL)
        if found:
            # Must be the actual installed name: on Termux, `dialog` is
            # commonly available where `whiptail` is not (see _wt_run, which
            # looks the binary up again by this exact name).
            _backend = found
        elif _curses_ok():
            _backend = "curses"
        else:
            _backend = "plain"
    return _backend


def reset() -> None:
    """Forget the cached backend (used by tests / --ui switches)."""
    global _backend, _interactive
    _backend = None
    _interactive = None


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
    try:
        proc = subprocess.run(
            [exe, *args, "--output-fd", str(write_fd)],
            pass_fds=(write_fd,),
            text=True,
        )
    except (OSError, ValueError):
        proc = None
    finally:
        os.close(write_fd)          # parent's copy is no longer needed
    # read_fd is owned by fdopen; the with-block closes it on exit
    try:
        with os.fdopen(read_fd, "r", encoding="utf-8", errors="replace") as handle:
            answer = handle.read()
    except OSError:
        answer = ""
    if proc is None:
        return None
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


def _wt_gauge(title: str, lead_in: float, seconds: float,
              done: Optional[object], on_lead_end: Optional[Callable[[], None]],
              cue: str, text: str) -> Optional[bool]:
    """One gauge box for the whole sequence: countdown -> recording.

    The changing label uses the "XXX" protocol. dialog understands it;
    whiptail's gauge parses every stdin line as a number, so it would sit at 0%
    showing the opening text and no countdown at all - the exact "nothing
    happens until it ends" report. For whiptail we return None so the caller
    draws the countdown on the terminal instead.

    Returns True when shown to the end, False when cancelled before the start,
    None when this backend cannot show a live label.
    """
    mode = backend()
    if mode != "dialog":
        return None
    # Disabled: dialog's gauge needs its "XXX\n<percent>\n<message>\nXXX\n"
    # protocol to update the label live - confirmed broken the same way as
    # whiptail's plain gauge on at least one real dialog build (Termux): it
    # sits showing the opening text with no live countdown, the exact
    # "nothing happens until it ends" report this function already avoids
    # for whiptail. Until that is pinned to a specific dialog version, always
    # fall through to the terminal countdown below instead - plain, but
    # confirmed to work everywhere. Re-enable (delete this return) once a
    # dialog build is confirmed to animate the gauge correctly.
    return None
    exe = _which((mode,))
    if not exe:
        return None
    try:
        proc = subprocess.Popen(
            [exe, "--title", title, "--gauge", text or "Get ready...",
             "12", "78", "0"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, text=True,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if proc.stdin is None:
        try:
            proc.kill()
        except Exception:
            pass
        return None

    total = max(0.1, lead_in + seconds)
    start = time.monotonic()
    lead_end = start + max(0.0, lead_in)
    fired = False
    ok = True
    try:
        while True:
            now = time.monotonic()
            elapsed = now - start
            if not fired and now >= lead_end:
                fired = True
                if on_lead_end is not None:
                    on_lead_end()
            if now >= lead_end:
                left = max(0.0, seconds - (now - lead_end))
                message = f"RECORDING - keep holding the fob   {left:.1f} s left"
            else:
                message = f"{cue} - recording starts in {lead_end - now:.1f} s"
            percent = min(100, int(elapsed / total * 100))
            # XTITLE protocol: lets the message change while the bar moves.
            proc.stdin.write(f"XXX\n{percent}\n{message}\nXXX\n")
            proc.stdin.flush()
            if done is not None and done.is_set():
                break
            if now >= start + total:
                break
            time.sleep(0.15)
        proc.stdin.write("XXX\n100\ndone\nXXX\n")
        proc.stdin.flush()
        proc.wait(timeout=5)
    except (OSError, ValueError, subprocess.SubprocessError):
        # If the countdown already fired, the capture is running: do not fall
        # back to another progress widget and restart it.
        ok = fired
        try:
            proc.kill()
        except Exception:
            pass
    finally:
        try:
            if proc.poll() is None:
                proc.wait(timeout=2)
        except Exception:
            pass
    return ok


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
        count = len(items)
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
                if index >= count:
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
                current = (current - 1) % count
            elif key in (curses.KEY_DOWN, ord("j")):
                current = (current + 1) % count
            elif key == curses.KEY_PPAGE:
                current = max(0, current - visible)
            elif key == curses.KEY_NPAGE:
                current = min(count - 1, current + visible)
            elif key in (curses.KEY_HOME, ord("g")):
                current = 0
            elif key in (curses.KEY_END, ord("G")):
                current = count - 1
            elif key in (curses.KEY_ENTER, 10, 13):
                return current
            elif key in (ord("q"), 27):
                return None
            elif ord("1") <= key <= ord("9"):
                index = key - ord("1")
                if index < count:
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


def _draw_bar(width: int, fraction: float) -> str:
    filled = int(max(0.0, min(1.0, fraction)) * width)
    return "#" * filled + "-" * (width - filled)


def _curses_progress(title: str, lead_in: float, seconds: float,
                     done: Optional[object],
                     on_lead_end: Optional[Callable[[], None]],
                     cue: str, text: str) -> object:
    def run(stdscr, curses):
        start = time.monotonic()
        lead_end = start + max(0.0, lead_in)
        fired = False
        stdscr.nodelay(True)
        while True:
            now = time.monotonic()
            if not fired and now >= lead_end:
                fired = True
                if on_lead_end is not None:
                    on_lead_end()
            height, width = stdscr.getmaxyx()
            stdscr.erase()
            stdscr.addnstr(0, 0, f" {title} ".ljust(width - 1), width - 1,
                           curses.A_REVERSE | curses.A_BOLD)
            if now < lead_end:
                left = lead_end - now
                lines = [cue, "", f"recording starts in {left:.1f} s"]
                fraction = 1.0 - left / max(0.001, lead_in)
            else:
                elapsed = now - lead_end
                left = max(0.0, seconds - elapsed)
                lines = [text or "Recording...", "", f"{left:.1f} s left"]
                fraction = 1.0 - (left / seconds if seconds else 1.0)
            row = 2
            for line in lines:
                stdscr.addnstr(row, 3, line, width - 6,
                               curses.A_BOLD if row == 2 else curses.A_NORMAL)
                row += 2
            stdscr.addnstr(row + 1, 3, f"[{_draw_bar(max(10, width - 12), fraction)}]",
                           width - 6, curses.A_NORMAL)
            stdscr.refresh()
            ch = stdscr.getch()
            if ch in (27, ord("q")):   # ESC / q aborts
                return None
            if done is not None and done.is_set():
                return True
            if now >= lead_end + seconds + 0.1:
                return True
            time.sleep(0.08)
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
    count = len(items)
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
        if raw.isdigit() and 1 <= int(raw) <= count:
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


def _plain_progress(title: str, lead_in: float, seconds: float,
                    done: Optional[object],
                    on_lead_end: Optional[Callable[[], None]],
                    cue: str, text: str) -> None:
    start = time.monotonic()
    lead_end = start + max(0.0, lead_in)
    end = lead_end + max(0.0, seconds)
    fired = False
    if lead_in <= 0:
        # Nothing to count down: start the worker before the first bar so the
        # recording covers exactly `seconds`, not the whole wait.
        fired = True
        if on_lead_end is not None:
            on_lead_end()
    print()
    print(f"== {title} ==")
    while True:
        now = time.monotonic()
        if not fired and now >= lead_end:
            fired = True
            if on_lead_end is not None:
                on_lead_end()
        if now < lead_end:
            left = lead_end - now
            bar = _draw_bar(20, 1.0 - left / max(0.001, lead_in))
            sys.stdout.write(f"\r   {cue}  in {left:4.1f}s   [{bar}]")
        else:
            elapsed = now - lead_end
            left = max(0.0, seconds - elapsed)
            bar = _draw_bar(20, 1.0 - (left / seconds if seconds else 1.0))
            sys.stdout.write(f"\r   RECORDING  {left:4.1f}s left  [{bar}]")
        sys.stdout.flush()
        if done is not None and done.is_set():
            break
        if now >= end:
            break
        time.sleep(0.08)
    print()


# --------------------------------- public API -------------------------------

def menu(title: str, items: Sequence[str], text: str = "", default: int = 0,
         height: Optional[int] = None, width: int = 78) -> Optional[int]:
    """Show a menu; returns the 0-based index or None when cancelled."""
    items = list(items)
    if not items:
        return None
    mode = backend()
    if mode in ("whiptail", "dialog"):
        # Grows with the text: a 17-frame catalogue used to be cut off at 20 rows.
        rows = height or min(42, max(12, len(items) + len(text.splitlines()) + 5))
        args = ["--title", title, "--default-item", str(default),
                "--menu", text or "Choose:", str(rows), str(width),
                str(min(len(items), 14))]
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
        # whiptail/dialog's own arg scanner (not a GNU "--"-aware one) reads an
        # init value starting with "-" as an unknown flag and the box fails to
        # open - not just here, but on every later re-open of a field that was
        # last saved negative (its new default is the same "-20"). A leading
        # space dodges that (argv[i][0] != '-'); ask_int/ask_float already
        # .strip() the typed-back answer, so the extra space never surfaces.
        init = f" {default}" if default.startswith("-") else default
        args = ["--title", title, "--inputbox", text or title, "12", "78", init]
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
        args = ["--title", title, "--yesno", text or title, "14", "78"]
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


def _wrapped_line_count(text: str, width: int) -> int:
    """How many terminal rows `text` needs once whiptail wraps it to `width`
    columns. Counting only literal "\\n"s (len(text.splitlines())) undercounts
    a long unwrapped paragraph - whiptail then draws a msgbox too short for
    its own wrapped text and silently truncates the bottom instead of
    scrolling."""
    total = 0
    for line in text.splitlines() or [""]:
        total += len(textwrap.wrap(line, width)) or 1
    return total


def msg(title: str, text: str = "") -> None:
    """Blocking information box."""
    mode = backend()
    if mode in ("whiptail", "dialog"):
        # 78-wide box, ~74 usable columns inside the border/padding - see
        # _wrapped_line_count for why this counts wrapped rows, not lines.
        rows = min(40, max(8, _wrapped_line_count(text or title, 74) + 6))
        _wt(["--title", title, "--msgbox", text or title, str(rows), "78"])
        return
    if mode == "curses":
        if _curses_textbox_text(title, text) is not _CURSES_FAILED:
            return
    print()
    print(f"== {title} ==")
    for line in text.splitlines():
        print(f"   {line}")


def _curses_textbox_text(title: str, text: str) -> object:
    def run(stdscr, curses):
        stdscr.erase()
        height, width = stdscr.getmaxyx()
        stdscr.addnstr(0, 0, f" {title} ".ljust(width - 1), width - 1,
                       curses.A_REVERSE | curses.A_BOLD)
        row = 2
        for line in text.splitlines():
            if row >= height - 2:
                stdscr.addnstr(height - 2, 2, "-- more (press a key) --",
                               width - 3, curses.A_DIM)
                stdscr.refresh()
                stdscr.getch()
                stdscr.erase()
                stdscr.addnstr(0, 0, f" {title} ".ljust(width - 1), width - 1,
                               curses.A_REVERSE | curses.A_BOLD)
                row = 2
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
    if mode in ("curses", "whiptail", "dialog"):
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


def progress(title: str, text: str = "", seconds: float = 0.0,
             done: Optional[object] = None, lead_in: float = 0.0,
             on_lead_end: Optional[Callable[[], None]] = None,
             cue: str = CUE_PRESS) -> bool:
    """Countdown + progress for one rxraw window.

    lead_in      seconds of visible countdown *before* anything is recorded
    on_lead_end  called exactly when the countdown hits zero (start the capture)
    done         threading.Event set by the worker; the bar closes as soon as it
                 is set, so a fast failure does not keep the user waiting
                 through the whole window

    Returns False only when the operator cancelled the countdown before the
    worker was started (nothing recorded); True otherwise.
    """
    lead = max(0.0, float(lead_in))
    window = max(0.0, float(seconds))
    mode = backend()
    if mode in ("whiptail", "dialog"):
        shown = _wt_gauge(title, lead, window, done, on_lead_end, cue, text)
        if shown is not None:
            return bool(shown)
    elif mode == "curses":
        result = _curses_progress(title, lead, window, done, on_lead_end, cue, text)
        if result is not _CURSES_FAILED:
            return bool(result)
    _plain_progress(title, lead, window, done, on_lead_end, cue, text)
    return True


def lead_in(title: str, text: str = "", seconds: float = 3.0,
            cue: str = CUE_PRESS) -> None:
    """Standalone countdown with no recording attached (used before rxraw when
    the caller wants the operator ready before the port is even configured)."""
    progress(title, text, 0.0, None, float(seconds), None, cue)
