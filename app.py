#!/usr/bin/env python3
"""The window: turns CD tracker on and off and shows what is playing."""
import asyncio
import os
import re
import signal
import sys
from pathlib import Path

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QDialogButtonBox, QFormLayout,
                               QHBoxLayout, QInputDialog, QLabel, QMessageBox, QPushButton,
                               QSpinBox, QVBoxLayout, QWidget)

import cdtracker as core
import common
import system

ICON = Path(__file__).resolve().parent / "assets" / "icon.png"
SHOWN = ("Probably", "Spotify:", "Shazam", "Discord refused", "Not on Spotify", "Microphone",
         "Can't open the microphone", "Could not")


class Worker(QThread):
    """Runs one of the core's commands in its own thread."""
    line = Signal(str)

    def __init__(self, command):
        super().__init__()
        self.command, self.error, self.stopping = command, "", False
        self.loop = self.task = None

    def run(self):
        common.log_sinks.append(self.line.emit)
        try:
            asyncio.run(self._main())
        except asyncio.CancelledError:
            pass
        except core.Fatal as e:
            self.error = str(e)
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
        finally:
            common.log_sinks.clear()

    async def _main(self):
        self.loop, self.task = asyncio.get_running_loop(), asyncio.current_task()
        if not self.stopping:
            await self.command()

    def stop(self):
        """The core pauses and unmutes Spotify before the thread ends."""
        self.stopping = True
        try:
            if self.loop:
                self.loop.call_soon_threadsafe(self.task.cancel)
        except RuntimeError:  # it has just ended by itself
            pass


class SourceDialog(QDialog):
    def __init__(self, parent, cfg, sources):
        super().__init__(parent)
        self.setWindowTitle("Listen from")
        self.source = QComboBox()
        self.source.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.source.setMinimumContentsLength(36)
        self.source.addItem("System default", common.DEFAULT_SOURCE)
        for name, label in sources:
            self.source.addItem(label, name)
        if self.source.findData(cfg["mic_source"]) < 0:
            self.source.addItem(f"{cfg['mic_source']} (not connected)", cfg["mic_source"])
        self.source.setCurrentIndex(self.source.findData(cfg["mic_source"]))
        self.volume = QSpinBox()
        self.volume.setRange(0, 100)
        self.volume.setSingleStep(5)
        self.volume.setSuffix(" %")
        self.volume.setSpecialValueText("don't change")  # shown for 0
        self.volume.setValue(cfg["mic_volume"] or 0)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                   | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form = QFormLayout(self)
        form.addRow("Source:", self.source)
        form.addRow("Volume while listening:", self.volume)
        form.addRow(buttons)

    def values(self):
        return {"mic_source": self.source.currentData(), "mic_volume": self.volume.value() or None}


class Window(QWidget):
    def __init__(self):
        super().__init__()
        self.worker, self.after, self.quitting = None, None, False
        self.normal = ("", "CD tracker")  # what to show again once a problem is over
        icon = QLabel()
        icon.setPixmap(QIcon(str(ICON)).pixmap(64, 64))
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.button = QPushButton()
        self.button.clicked.connect(self.toggle)
        source = QPushButton("Source…")
        source.clicked.connect(self.setup_source)
        spotify = QPushButton("Spotify…")
        spotify.clicked.connect(self.setup_spotify)
        discord = QPushButton("Discord…")
        discord.clicked.connect(self.setup_discord)

        top = QHBoxLayout()
        top.addWidget(icon)
        top.addWidget(self.status, 1)
        buttons = QHBoxLayout()
        buttons.addWidget(self.button, 1)
        buttons.addWidget(source)
        buttons.addWidget(spotify)
        buttons.addWidget(discord)
        layout = QVBoxLayout(self)
        layout.addLayout(top, 1)
        layout.addLayout(buttons)
        self.resize(480, 150)
        self.idle("Click “Spotify…” to connect your account.")

    def say(self, msg, title="CD tracker"):
        self.status.setText(msg)
        self.setWindowTitle(title)

    def show_normal(self, *text):
        self.normal = text
        self.say(*text)

    def idle(self, msg):
        self.button.setEnabled(True)
        self.button.setText("Listen to CD")
        self.say(msg)

    def launch(self, command, msg):
        self.worker = Worker(command)
        self.worker.line.connect(self.read)
        self.worker.finished.connect(self.finished)
        self.button.setText("Stop")
        self.show_normal(msg)
        self.worker.start()

    def listen(self):
        cfg = core.load_config()
        self.launch(lambda: core.cmd_run(cfg), "Listening…")

    def stop(self, after=None):
        """Stops the current work, then calls `after`."""
        self.after = after
        if self.worker:
            self.button.setEnabled(False)
            self.say("Stopping…")
            self.worker.stop()
        elif after:
            self.after = None
            after()

    def toggle(self):
        if self.worker:
            self.stop()
        else:
            self.listen()

    def read(self, msg):
        if not self.worker or self.worker.stopping:
            return
        if msg.startswith("Playing: "):
            song = re.sub(r" \(\d+:\d\d\)$", "", msg[9:])
            self.show_normal(f"Playing from CD:\n{song}", song)
        elif msg.startswith("Paused"):
            self.show_normal("Silence, waiting for music")
        elif msg == "Working again":
            self.say(*self.normal)
        elif msg.startswith(SHOWN):
            self.say(msg[:200])

    def finished(self):
        worker, self.worker = self.worker, None
        worker.wait()
        self.idle(worker.error or "Off")
        after, self.after = self.after, None
        if self.quitting:
            QApplication.quit()
        elif after:
            after()
        elif not worker.error and not worker.stopping:  # logged in
            self.listen()

    def setup_source(self):
        cfg = core.load_config()
        dialog = SourceDialog(self, cfg, asyncio.run(system.list_sources()))
        if not dialog.exec():
            return
        new = {**cfg, **dialog.values()}
        if new == cfg:
            return
        core.save_private(core.CONFIG_FILE, new)
        if self.worker:
            self.stop(after=self.listen)

    def setup_spotify(self):
        cfg = core.load_config()
        value, ok = QInputDialog.getText(
            self, "Connect Spotify",
            "Create an app on developer.spotify.com/dashboard (Web API) with the Redirect URI\n"
            f"{core.REDIRECT_URI}\nand paste its Client ID:", text=cfg["client_id"])
        value = value.strip()
        if not ok:
            return
        if not re.fullmatch(r"[0-9a-f]{32}", value):
            QMessageBox.warning(self, "CD tracker",
                                "The Client ID is 32 characters (digits and letters a-f).")
            return
        self.stop(after=lambda: self.launch(
            lambda: core.cmd_login(cfg, value), "Log in to Spotify in your browser…"))

    def setup_discord(self):
        cfg = core.load_config()
        value, ok = QInputDialog.getText(
            self, "Discord status",
            "Application ID from discord.com/developers/applications\n(empty = turn status off):",
            text=cfg["discord_client_id"])
        value = value.strip()
        if not ok or value == cfg["discord_client_id"]:
            return
        if value and not re.fullmatch(r"\d{17,20}", value):
            QMessageBox.warning(self, "CD tracker", "The Application ID is 17-20 digits.")
            return
        core.save_private(core.CONFIG_FILE, {**cfg, "discord_client_id": value})
        if self.worker:
            self.stop(after=self.listen)

    def closeEvent(self, event):
        """Let the core pause and unmute Spotify first."""
        if not self.worker:
            event.accept()
            QApplication.quit()
            return
        event.ignore()
        if not self.quitting:
            self.quitting = True
            QTimer.singleShot(15000, QApplication.quit)
            self.stop()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("CD tracker")
    app.setDesktopFileName("cdtracker")
    app.setWindowIcon(QIcon(str(ICON)))
    app.setQuitOnLastWindowClosed(False)
    if "--smoke-test" in sys.argv:  # used by CI to check that the packaged app starts
        window = Window()
        window.show()
        QTimer.singleShot(1000, app.quit)
        sys.exit(app.exec() or int(window.windowIcon().isNull()))
    try:
        lock = core.single_instance("app.lock")
    except core.Fatal as e:
        QMessageBox.information(None, "CD tracker", str(e))
        return
    window = Window()
    window.show()
    if core.load_config()["client_id"] and core.TOKEN_FILE.exists():
        window.listen()
    signal.signal(signal.SIGTERM, lambda *_: window.close())
    tick = QTimer()  # lets Python handle signals
    tick.timeout.connect(lambda: None)
    tick.start(500)
    app.exec()
    lock.close()
    if window.worker and not window.worker.wait(1000):
        os._exit(1)  # stuck, don't hang forever


if __name__ == "__main__":
    main()
