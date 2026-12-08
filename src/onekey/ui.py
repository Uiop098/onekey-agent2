"""Terminal styling: colours, boxes, spinner. Degrades cleanly on dumb terminals."""

from __future__ import annotations

import contextlib
import itertools
import os
import re
import shutil
import sys
import textwrap
import threading
import time

ANSI = {
    "bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33",
    "blue": "34", "magenta": "35", "cyan": "36", "gray": "90",
}
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


class UI:
    def __init__(self, out=None, color=None, unicode_ok=None):
        self.out = out if out is not None else sys.stdout
        self.tty = bool(getattr(self.out, "isatty", lambda: False)())
        term_ok = os.environ.get("TERM") != "dumb"
        self.color = (
            (self.tty and term_ok and not os.environ.get("NO_COLOR"))
            if color is None else color
        )
        self.animate = self.tty and term_ok
        self._sbuf, self._code = "", False
        enc = (getattr(self.out, "encoding", None) or "").lower()
        self.unicode = ("utf" in enc) if unicode_ok is None else unicode_ok
        if self.unicode:
            self.box = dict(tl="╭", tr="╮", bl="╰", br="╯", h="─", v="│")
            self.sym = dict(ok="✓", bad="✗", arrow="›", dot="·", bar="▎", mark="◆", prompt="❯", star="✦")
            self.frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
        else:
            self.box = dict(tl="+", tr="+", bl="+", br="+", h="-", v="|")
            self.sym = dict(ok="ok", bad="x", arrow=">", dot="-", bar="|", mark="*", prompt=">", star="+")
            self.frames = "|/-\\"

    # -- basics ----------------------------------------------------------
    def paint(self, text: str, *styles: str) -> str:
        if not self.color or not styles:
            return text
        return f"\x1b[{';'.join(ANSI[s] for s in styles)}m{text}\x1b[0m"

    def width(self) -> int:
        return max(40, min(100, shutil.get_terminal_size((80, 24)).columns))

    def p(self, text: str = "") -> None:
        print(text, file=self.out)
        try:
            self.out.flush()
        except Exception:
            pass

    # -- blocks ----------------------------------------------------------
    def panel(self, title: str, lines, style: str = "cyan") -> None:
        b, w = self.box, self.width()
        inner = w - 4
        top = f"{b['tl']}{b['h']} {title} " + b["h"] * max(0, w - 5 - len(title)) + b["tr"]
        self.p(self.paint(top, style))
        for line in lines:
            text, st = (line if isinstance(line, tuple) else (line, None))
            for chunk in (textwrap.wrap(text, inner) or [""]):
                pad = " " * (inner - len(chunk))
                body = self.paint(chunk, st) if st else chunk
                self.p(f"{self.paint(b['v'], style)} {body}{pad} {self.paint(b['v'], style)}")
        self.p(self.paint(b["bl"] + b["h"] * (w - 2) + b["br"], style))

    def rule(self, title: str = "") -> None:
        w = self.width()
        if title:
            line = f"{self.box['h'] * 2} {title} " + self.box["h"] * max(0, w - len(title) - 4)
        else:
            line = self.box["h"] * w
        self.p(self.paint(line, "gray"))

    def say(self, text: str) -> None:
        bar = self.paint(self.sym["bar"], "cyan")
        for para in text.strip().splitlines() or [""]:
            for chunk in (textwrap.wrap(para, self.width() - 4) or [""]):
                self.p(f"{bar} {chunk}")

    def step(self, tool: str, detail: str) -> None:
        room = self.width() - len(tool) - 6
        detail = detail.replace("\n", " ")
        if len(detail) > room:
            detail = detail[: max(0, room - 3)] + "..."
        self.p(f"  {self.paint(self.sym['arrow'], 'cyan')} {self.paint(tool, 'bold')} {self.paint(detail, 'dim')}")

    def result(self, ok: bool, text: str) -> None:
        text = (text.strip().splitlines() or [""])[0]
        room = self.width() - 8
        if len(text) > room:
            text = text[: room - 3] + "..."
        mark = self.paint(self.sym["ok"], "green") if ok else self.paint(self.sym["bad"], "red")
        self.p(f"    {mark} {self.paint(text, 'dim' if ok else 'red')}")

    def info(self, text: str) -> None:
        self.p(self.paint(text, "dim"))

    def warn(self, text: str) -> None:
        self.p(self.paint(f"! {text}", "yellow"))

    def error(self, text: str) -> None:
        print(self.paint(f"error: {text}", "red"), file=sys.stderr)

    def good(self, text: str) -> None:
        self.p(self.paint(f"{self.sym['ok']} {text}", "green"))

    # -- input -----------------------------------------------------------
    def prompt_text(self) -> str:
        mark = f"{self.sym['prompt']} "
        if not self.color:
            return mark
        # \001..\002 keep readline's cursor maths right
        return f"\001\x1b[36;1m\002{mark}\001\x1b[0m\002"

    def choose(self, question: str) -> str:
        """Ask yes / no / always. Returns 'yes', 'no' or 'always'."""
        try:
            raw = input(self.paint(f"  ? {question} ", "yellow") + "[y/N/a(lways)] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print(file=self.out)
            return "no"
        return {"y": "yes", "yes": "yes", "a": "always", "always": "always"}.get(raw, "no")

    def confirm(self, question: str, default: bool = True) -> bool:
        hint = "[Y/n]" if default else "[y/N]"
        try:
            raw = input(self.paint(f"? {question} ", "yellow") + hint + " ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print(file=self.out)
            return False
        return default if not raw else raw.startswith("y")

    # -- live status -----------------------------------------------------------
    def live(self, label: str) -> "Spin":
        return Spin(self, label).start()

    @contextlib.contextmanager
    def spinner(self, label: str):
        spin = self.live(label)
        try:
            yield
        finally:
            spin.stop()

    # -- streamed assistant text, rendered as light markdown ----------------------
    def stream(self, text: str) -> None:
        self._sbuf += text
        while "\n" in self._sbuf:
            line, self._sbuf = self._sbuf.split("\n", 1)
            self._emit_md(line)

    def stream_end(self) -> None:
        if self._sbuf.strip():
            self._emit_md(self._sbuf)
        self._sbuf, self._code = "", False

    def _inline(self, text: str) -> str:
        if not self.color:
            return text
        text = re.sub(r"\*\*(.+?)\*\*", lambda m: self.paint(m.group(1), "bold"), text)
        return re.sub(r"`([^`\n]+)`", lambda m: self.paint(m.group(1), "cyan"), text)

    def _emit_md(self, line: str) -> None:
        bar = self.paint(self.sym["bar"], "cyan")
        stripped = line.strip()
        if stripped.startswith("```"):
            self._code = not self._code
            return
        if self._code:
            self.p(f"{bar}   {self.paint(line.rstrip(), 'gray')}")
            return
        if not stripped:
            self.p(bar)
            return
        indent = len(line) - len(line.lstrip())
        head = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        if head:
            self.p(f"{bar} {self.paint(head.group(2), 'bold', 'cyan')}")
            return
        bullet = re.match(r"^[-*]\s+(.*)$", stripped)
        first, rest, body = "", "", stripped
        if bullet:
            first, rest, body = " " * indent + self.sym["dot"] + " ", " " * (indent + 2), bullet.group(1)
        wrapped = textwrap.wrap(body, max(20, self.width() - 4 - len(first))) or [""]
        for i, chunk in enumerate(wrapped):
            self.p(f"{bar} {first if i == 0 else rest}{self._inline(chunk)}")

    def diff(self, text: str, limit: int = 14) -> None:
        shown = 0
        for line in text.splitlines():
            if line.startswith(("---", "+++")):
                continue
            if shown >= limit:
                self.p(self.paint("      ...", "gray"))
                break
            style = "green" if line.startswith("+") else "red" if line.startswith("-") else "gray"
            self.p("      " + self.paint(line[: self.width() - 8], style))
            shown += 1

    def quiet(self) -> "UI":
        """A UI that swallows output (used by subagents)."""
        import io
        return UI(out=io.StringIO(), color=False, unicode_ok=self.unicode)


class Spin:
    def __init__(self, ui: UI, label: str):
        self.ui, self.label = ui, label
        self.stop_event, self.thread = threading.Event(), None

    def start(self) -> "Spin":
        ui = self.ui
        if not ui.animate:
            return self

        def spin():
            for frame in itertools.cycle(ui.frames):
                if self.stop_event.is_set():
                    break
                ui.out.write(f"\r{ui.paint(frame, 'cyan')} {ui.paint(self.label, 'dim')}")
                ui.out.flush()
                time.sleep(0.09)

        self.thread = threading.Thread(target=spin, daemon=True)
        self.thread.start()
        return self

    def stop(self) -> None:
        if self.thread is None:
            return
        self.stop_event.set()
        self.thread.join()
        self.thread = None
        self.ui.out.write("\r" + " " * (len(self.label) + 4) + "\r")
        self.ui.out.flush()
