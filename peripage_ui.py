#!/usr/bin/env python3
# Copyright (C) 2026 Spyro24
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""PySide6 desktop control panel for the PeriPage A6 IPP bridge.

Runs the IPP/mDNS server in-process and exposes the thermal-printer settings
(density, feed, label mode, dithering, brightness/contrast), a test page and
a paper-feed button. Settings are stored in ~/.config/peripage-bridge/config.json.

Usage:
    python3 peripage_ui.py
    python3 peripage_ui.py --dry-run /tmp/pp_out.bin --no-mdns
    python3 peripage_bridge.py --ui
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time

try:
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtGui import QBrush, QColor, QGuiApplication
    from PySide6.QtWidgets import (
        QApplication, QButtonGroup, QCheckBox, QComboBox, QFrame,
        QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
        QProgressBar, QPushButton, QScrollArea, QSlider, QSpinBox, QVBoxLayout,
        QWidget,
    )
except ImportError:  # pragma: no cover
    print("PySide6 is required: python3 -m pip install PySide6", file=sys.stderr)
    sys.exit(2)

import peripage_bridge as pb

DENSITY_OPTIONS = [("Auto", None), ("Light", 0), ("Medium", 1), ("Dark", 2)]
DITHER_OPTIONS = [("Floyd–Steinberg", "floyd"), ("Bayer 8×8", "bayer"), ("Threshold", "threshold")]

STYLESHEET = """
QWidget {
    color: #e8eaed;
    font-family: "Inter", "Segoe UI", "Noto Sans", sans-serif;
    font-size: 13px;
}
QWidget#root, QScrollArea {
    background: #121417;
}
QLabel, QCheckBox {
    background: transparent;
}
QFrame#card {
    background: #1b1f25;
    border: 1px solid #282e37;
    border-radius: 14px;
}
QLabel#title { font-size: 24px; font-weight: 700; color: #ffffff; }
QLabel#subtitle { color: #8b93a1; font-size: 12px; }
QLabel#section { font-weight: 700; color: #aeb7c4; font-size: 11px; letter-spacing: 1px; }
QLabel#muted { color: #7d8794; font-size: 11px; }
QLabel#value { color: #fbbf24; font-weight: 600; font-size: 12px; }
QLabel#rowlabel { color: #d6dbe3; }
QLabel#saved { color: #34d399; font-size: 11px; font-weight: 600; }
QLabel#pill { border-radius: 11px; padding: 4px 12px; font-weight: 700; font-size: 12px; }
QLineEdit {
    background: #12151a;
    border: 1px solid #2a313b;
    border-radius: 8px;
    padding: 6px 9px;
    color: #cfd6e0;
    font-family: "DejaVu Sans Mono", monospace;
    font-size: 11px;
    selection-background-color: #f59e0b;
}
QPushButton {
    background: #262c35;
    border: 1px solid #333b47;
    border-radius: 9px;
    padding: 8px 14px;
    color: #e8eaed;
    font-weight: 600;
}
QPushButton:hover { background: #2e3540; }
QPushButton:pressed { background: #20252d; }
QPushButton#primary { background: #f59e0b; border-color: #f59e0b; color: #17120a; }
QPushButton#primary:hover { background: #fbbf24; }
QPushButton#primary:disabled { background: #4a3f2a; border-color: #4a3f2a; color: #9b8a6a; }
QPushButton#ghost { background: transparent; border: 1px solid #333b47; color: #b6bfcc; padding: 6px 10px; font-size: 12px; }
QPushButton#ghost:hover { background: #262c35; }
QPushButton#seg { background: #161a20; border: 1px solid #2a313b; border-radius: 8px; padding: 7px 0; font-weight: 600; color: #9aa4b2; }
QPushButton#seg:checked { background: #f59e0b; border-color: #f59e0b; color: #17120a; }
QPushButton#seg:hover:!checked { background: #232932; }
QSlider::groove:horizontal { height: 4px; background: #2b323c; border-radius: 2px; }
QSlider::sub-page:horizontal { background: #f59e0b; border-radius: 2px; }
QSlider::handle:horizontal { width: 14px; height: 14px; margin: -6px 0; border-radius: 8px; background: #fbbf24; border: 2px solid #1b1f25; }
QSlider::handle:horizontal:disabled { background: #4b5260; }
QSlider::sub-page:horizontal:disabled { background: #3a4049; }
QComboBox, QSpinBox { background: #12151a; border: 1px solid #2a313b; border-radius: 8px; padding: 5px 9px; color: #e8eaed; }
QComboBox { min-width: 150px; }
QSpinBox::up-button, QSpinBox::down-button { width: 14px; border: none; background: #1b1f25; }
QProgressBar { background: #12151a; border: 1px solid #2a313b; border-radius: 4px; }
QProgressBar::chunk { background: #34d399; border-radius: 3px; }
QComboBox::drop-down { border: none; width: 22px; }
QComboBox QAbstractItemView { background: #1b1f25; border: 1px solid #2a313b; selection-background-color: #f59e0b; selection-color: #17120a; outline: 0; }
QCheckBox { spacing: 8px; color: #d6dbe3; }
QCheckBox::indicator { width: 38px; height: 20px; border-radius: 10px; background: #2a313b; border: 1px solid #333b47; }
QCheckBox::indicator:checked { background: #f59e0b; border-color: #f59e0b; }
QListWidget { background: transparent; border: none; outline: 0; }
QListWidget::item { padding: 5px 2px; border-bottom: 1px solid #232830; color: #cfd6e0; font-size: 12px; }
QListWidget::item:disabled { color: #6b7482; }
QFrame#divider { background: #262c35; border: none; max-height: 1px; min-height: 1px; }
QScrollArea { border: none; background: transparent; }
QScrollBar:vertical { background: transparent; width: 8px; margin: 0; }
QScrollBar::handle:vertical { background: #333b47; border-radius: 4px; min-height: 30px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QAbstractScrollArea::corner { background: transparent; }
"""


class Controller:
    """Owns PrinterState plus the IPP HTTP server and mDNS responder."""

    def __init__(self, args):
        self.args = args
        self.state = pb.PrinterState(args)
        self.server = None
        self.mdns = None
        self.error = ""

    def start(self) -> bool:
        try:
            self.server = pb.IppServer((self.args.host, self.args.port), self.state)
        except Exception as exc:  # noqa: BLE001
            self.error = f"Cannot listen on {self.args.host}:{self.args.port}: {exc}"
            logging.exception("IPP server failed to start")
            return False
        threading.Thread(target=self.server.serve_forever, name="ipp-server", daemon=True).start()
        if not self.args.no_mdns:
            try:
                self.mdns = pb.MdnsResponder(self.state)
                self.mdns.start()
                self.state.mdns_running = True
            except Exception:
                logging.warning("mDNS advertisement unavailable", exc_info=True)
                self.mdns = None
        return True

    def stop(self):
        if self.mdns is not None:
            try:
                self.mdns.stop()
            except Exception:
                pass
            self.mdns = None
        self.state.mdns_running = False
        if self.server is not None:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:
                pass
            self.server = None


class MainWindow(QWidget):
    def __init__(self, controller: Controller):
        super().__init__()
        self.ctrl = controller
        self.state = controller.state
        self._loading = False
        self._job_sig = None
        self._usb_sig = None
        self._notice = ""
        self._notice_until = 0.0
        self._restore_timers: list[QTimer] = []
        self.setWindowTitle(f"{self.state.name} · PeriPage Bridge")
        self.setMinimumWidth(460)
        self.setStyleSheet(STYLESHEET)
        self._build()
        self._fit_window()
        self._load_settings(self.state.get_settings())
        self._poll = QTimer(self)
        self._poll.setInterval(400)
        self._poll.timeout.connect(self.refresh)
        self._poll.start()
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(220)
        self._save_timer.timeout.connect(self._save_settings)
        self._save_clear = QTimer(self)
        self._save_clear.setSingleShot(True)
        self._save_clear.setInterval(1400)
        self._save_clear.timeout.connect(self.saved_label.hide)
        self.refresh()

    # ------------------------------------------------------------------ layout

    def _card(self) -> tuple[QFrame, QVBoxLayout]:
        card = QFrame()
        card.setObjectName("card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(15, 12, 15, 12)
        lay.setSpacing(8)
        return card, lay

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        outer.addWidget(scroll)
        holder = QWidget()
        holder.setObjectName("root")
        scroll.setWidget(holder)
        root = QVBoxLayout(holder)
        root.setContentsMargins(16, 14, 16, 12)
        root.setSpacing(10)

        # Header
        head = QHBoxLayout()
        titles = QVBoxLayout()
        titles.setSpacing(2)
        title = QLabel("PeriPage A6")
        title.setObjectName("title")
        sub = QLabel("Thermal printer bridge · USB")
        sub.setObjectName("subtitle")
        titles.addWidget(title)
        titles.addWidget(sub)
        head.addLayout(titles)
        head.addStretch(1)
        self.status_pill = QLabel("Idle")
        self.status_pill.setObjectName("pill")
        self.status_pill.setAlignment(Qt.AlignCenter)
        head.addWidget(self.status_pill, 0, Qt.AlignTop)
        root.addLayout(head)

        # Connection card
        c_card, c_lay = self._card()
        c_lay.addWidget(self._section("CONNECTION"))
        c_lay.addLayout(self._copy_row("IPP address", self.state.uri))
        self.cups_cmd = (f"lpadmin -p {self.state.name} -E -v {self.state.uri} -m everywhere")
        c_lay.addLayout(self._copy_row("Add to CUPS", self.cups_cmd))
        root.addWidget(c_card)

        # USB printer card
        u_card, u_lay = self._card()
        u_head = QHBoxLayout()
        u_head.addWidget(self._section("USB PRINTER"))
        u_head.addStretch(1)
        self.usb_reset_btn = QPushButton("Reset USB")
        self.usb_reset_btn.setObjectName("ghost")
        self.usb_reset_btn.setCursor(Qt.PointingHandCursor)
        self.usb_reset_btn.clicked.connect(self._reset_usb)
        u_head.addWidget(self.usb_reset_btn)
        u_lay.addLayout(u_head)
        self.usb_title = QLabel("Scanning…")
        self.usb_title.setStyleSheet("font-weight: 700; font-size: 14px; background: transparent;")
        self.usb_title.setTextInteractionFlags(Qt.TextSelectableByMouse)
        u_lay.addWidget(self.usb_title)
        self.usb_detail = QLabel("—")
        self.usb_detail.setObjectName("muted")
        self.usb_detail.setWordWrap(True)
        self.usb_detail.setTextInteractionFlags(Qt.TextSelectableByMouse)
        u_lay.addWidget(self.usb_detail)
        bat_row = QHBoxLayout()
        bat_cap = QLabel("Battery")
        bat_cap.setObjectName("muted")
        bat_row.addWidget(bat_cap)
        bat_row.addStretch(1)
        self.battery_bar = QProgressBar()
        self.battery_bar.setRange(0, 100)
        self.battery_bar.setValue(0)
        self.battery_bar.setTextVisible(False)
        self.battery_bar.setFixedSize(110, 10)
        bat_row.addWidget(self.battery_bar)
        self.battery_label = QLabel("—")
        self.battery_label.setStyleSheet("font-weight: 700; background: transparent; min-width: 34px;")
        bat_row.addWidget(self.battery_label)
        u_lay.addLayout(bat_row)
        did_row = QHBoxLayout()
        did_cap = QLabel("Device ID")
        did_cap.setObjectName("muted")
        did_row.addWidget(did_cap)
        self.device_id_label = QLabel("—")
        self.device_id_label.setWordWrap(True)
        self.device_id_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.device_id_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.device_id_label.setStyleSheet("font-size: 11px; background: transparent;")
        did_row.addWidget(self.device_id_label, 1)
        u_lay.addLayout(did_row)
        pstat_row = QHBoxLayout()
        pstat_cap = QLabel("Printer status")
        pstat_cap.setObjectName("muted")
        pstat_row.addWidget(pstat_cap)
        pstat_row.addStretch(1)
        self.printer_status_label = QLabel("—")
        self.printer_status_label.setStyleSheet("font-weight: 700; background: transparent;")
        pstat_row.addWidget(self.printer_status_label)
        u_lay.addLayout(pstat_row)
        self.usb_settings = QLabel("")
        self.usb_settings.setObjectName("muted")
        self.usb_settings.setWordWrap(True)
        u_lay.addWidget(self.usb_settings)
        root.addWidget(u_card)

        # Settings card
        s_card, s_lay = self._card()
        sec_row = QHBoxLayout()
        sec_row.addWidget(self._section("PRINT SETTINGS"))
        sec_row.addStretch(1)
        self.saved_label = QLabel("Saved")
        self.saved_label.setObjectName("saved")
        self.saved_label.hide()
        sec_row.addWidget(self.saved_label)
        reset_btn = QPushButton("Reset")
        reset_btn.setObjectName("ghost")
        reset_btn.setCursor(Qt.PointingHandCursor)
        reset_btn.clicked.connect(self._reset_defaults)
        sec_row.addWidget(reset_btn)
        s_lay.addLayout(sec_row)

        # Density segmented control
        s_lay.addWidget(self._row_label("Density"))
        seg_row = QHBoxLayout()
        seg_row.setSpacing(6)
        self.density_group = QButtonGroup(self)
        self.density_group.setExclusive(True)
        self.density_buttons: dict[int, QPushButton] = {}
        for idx, (label, value) in enumerate(DENSITY_OPTIONS):
            btn = QPushButton(label)
            btn.setObjectName("seg")
            btn.setCheckable(True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda _=False, v=value: self._on_change())
            self.density_group.addButton(btn, idx)
            self.density_buttons[idx] = btn
            seg_row.addWidget(btn)
        s_lay.addLayout(seg_row)

        # Dither
        dither_row = QHBoxLayout()
        dither_row.addWidget(self._row_label("Dithering"))
        dither_row.addStretch(1)
        self.dither_combo = QComboBox()
        for label, value in DITHER_OPTIONS:
            self.dither_combo.addItem(label, value)
        self.dither_combo.currentIndexChanged.connect(self._on_dither_changed)
        dither_row.addWidget(self.dither_combo)
        s_lay.addLayout(dither_row)

        self.threshold_box = QWidget()
        t_lay = QVBoxLayout(self.threshold_box)
        t_lay.setContentsMargins(0, 0, 0, 0)
        t_lay.setSpacing(4)
        self.threshold_slider, self.threshold_value = self._slider_row(t_lay, "Threshold", 0, 255, 128)
        s_lay.addWidget(self.threshold_box)
        self.feed_slider, self.feed_value = self._slider_row(s_lay, "Feed after print", 0, 300, 8, suffix=" mm")
        self.feed_after_check = self._switch_row(s_lay, "Feed after every print",
                                                 "Advance paper after each job")
        mf_row = QHBoxLayout()
        mf_row.setSpacing(10)
        mf_lbl = self._row_label("Manual feed")
        mf_lbl.setFixedWidth(128)
        mf_row.addWidget(mf_lbl)
        mf_row.addStretch(1)
        self.manual_feed_spin = QSpinBox()
        self.manual_feed_spin.setRange(0, 300)
        self.manual_feed_spin.setSuffix(" mm")
        self.manual_feed_spin.setFixedWidth(100)
        self.manual_feed_spin.valueChanged.connect(lambda _: self._on_change())
        mf_row.addWidget(self.manual_feed_spin)
        s_lay.addLayout(mf_row)
        self.label_check = self._switch_row(s_lay, "Label mode",
                                            "Send label/gap command after each page")

        div = QFrame()
        div.setObjectName("divider")
        s_lay.addWidget(div)

        s_lay.addWidget(self._section("IMAGE"))
        self.brightness_slider, self.brightness_value = self._slider_row(
            s_lay, "Brightness", -100, 100, 0, signed=True)
        self.contrast_slider, self.contrast_value = self._slider_row(
            s_lay, "Contrast", -100, 100, 0, signed=True)
        root.addWidget(s_card)

        # Actions
        act = QHBoxLayout()
        act.setSpacing(10)
        self.test_btn = QPushButton("Print test page")
        self.test_btn.setObjectName("primary")
        self.test_btn.setCursor(Qt.PointingHandCursor)
        self.test_btn.setMinimumHeight(40)
        self.test_btn.clicked.connect(self._print_test)
        feed_btn = QPushButton("Feed paper")
        feed_btn.setCursor(Qt.PointingHandCursor)
        feed_btn.setMinimumHeight(40)
        feed_btn.clicked.connect(self._feed)
        act.addWidget(self.test_btn, 2)
        act.addWidget(feed_btn, 1)
        root.addLayout(act)

        # Jobs card
        j_card, j_lay = self._card()
        j_lay.addWidget(self._section("RECENT JOBS"))
        self.jobs_list = QListWidget()
        self.jobs_list.setMinimumHeight(84)
        self.jobs_list.setMaximumHeight(128)
        self.jobs_list.setSelectionMode(QListWidget.NoSelection)
        self.jobs_list.setFocusPolicy(Qt.NoFocus)
        j_lay.addWidget(self.jobs_list)
        root.addWidget(j_card)

        # Footer
        foot = QHBoxLayout()
        self.server_label = QLabel()
        self.server_label.setObjectName("muted")
        foot.addWidget(self.server_label)
        foot.addStretch(1)
        backend = QLabel(f"Backend: {self.state.args.backend}")
        backend.setObjectName("muted")
        foot.addWidget(backend)
        root.addLayout(foot)
        root.addStretch(1)
        self._holder = holder

    def _fit_window(self):
        screen = QApplication.primaryScreen()
        avail = screen.availableGeometry().height() - 80 if screen else 860
        self.resize(500, max(560, min(860, avail)))

    def _section(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("section")
        return lbl

    def _row_label(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("rowlabel")
        return lbl

    def _switch_row(self, layout: QVBoxLayout, title: str, caption: str) -> QCheckBox:
        row = QHBoxLayout()
        text = QVBoxLayout()
        text.setSpacing(0)
        text.addWidget(self._row_label(title))
        cap = QLabel(caption)
        cap.setObjectName("muted")
        text.addWidget(cap)
        row.addLayout(text)
        row.addStretch(1)
        check = QCheckBox()
        check.toggled.connect(lambda _: self._on_change())
        row.addWidget(check)
        layout.addLayout(row)
        return check

    def _copy_row(self, title: str, text: str) -> QVBoxLayout:
        box = QVBoxLayout()
        box.setSpacing(4)
        lbl = QLabel(title)
        lbl.setObjectName("muted")
        box.addWidget(lbl)
        row = QHBoxLayout()
        row.setSpacing(8)
        edit = QLineEdit(text)
        edit.setReadOnly(True)
        edit.setCursorPosition(0)
        row.addWidget(edit, 1)
        btn = QPushButton("Copy")
        btn.setObjectName("ghost")
        btn.setCursor(Qt.PointingHandCursor)
        btn.setFixedWidth(62)
        btn.clicked.connect(lambda _=False, b=btn, t=text: self._copy(b, t))
        row.addWidget(btn)
        box.addLayout(row)
        return box

    def _slider_row(self, layout: QVBoxLayout, title: str, lo: int, hi: int,
                    value: int, suffix: str = "", signed: bool = False):
        row = QHBoxLayout()
        row.setSpacing(10)
        lbl = self._row_label(title)
        lbl.setFixedWidth(128)
        row.addWidget(lbl)
        slider = QSlider(Qt.Horizontal)
        slider.setRange(lo, hi)
        slider.setValue(value)
        slider.setCursor(Qt.PointingHandCursor)
        row.addWidget(slider, 1)
        val = QLabel()
        val.setObjectName("value")
        val.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        val.setFixedWidth(64)
        row.addWidget(val)
        layout.addLayout(row)

        def fmt(v: int) -> str:
            if signed:
                return f"{v:+d}" if v else "0"
            return f"{v}{suffix}"

        val.setText(fmt(value))
        slider.valueChanged.connect(lambda v, l=val, f=fmt: l.setText(f(v)))
        slider.valueChanged.connect(lambda _: self._on_change())
        return slider, val

    # ---------------------------------------------------------------- settings

    def _load_settings(self, st: dict):
        self._loading = True
        try:
            density = st.get("density")
            for idx, (_, value) in enumerate(DENSITY_OPTIONS):
                self.density_buttons[idx].setChecked(value == density)
            dither = st.get("dither", "floyd")
            pos = max(0, self.dither_combo.findData(dither))
            self.dither_combo.setCurrentIndex(pos)
            self.threshold_slider.setValue(int(st.get("threshold", 128)))
            self.feed_slider.setValue(int(round(float(st.get("feed_mm", 8.0)))))
            self.feed_after_check.setChecked(bool(st.get("feed_after_print", True)))
            self.manual_feed_spin.setValue(int(round(float(st.get("manual_feed_mm", 10.0)))))
            self.label_check.setChecked(bool(st.get("label_mode", False)))
            self.brightness_slider.setValue(int(st.get("brightness", 0)))
            self.contrast_slider.setValue(int(st.get("contrast", 0)))
            self._update_threshold_state()
        finally:
            self._loading = False

    def _collect_settings(self) -> dict:
        checked = self.density_group.checkedId()
        density = DENSITY_OPTIONS[checked][1] if checked >= 0 else None
        return {
            "density": density,
            "dither": self.dither_combo.currentData(),
            "threshold": self.threshold_slider.value(),
            "feed_mm": float(self.feed_slider.value()),
            "feed_after_print": self.feed_after_check.isChecked(),
            "manual_feed_mm": float(self.manual_feed_spin.value()),
            "label_mode": self.label_check.isChecked(),
            "brightness": self.brightness_slider.value(),
            "contrast": self.contrast_slider.value(),
        }

    def _on_change(self, *_, timer: bool = True):
        if self._loading:
            return
        if timer:
            self._save_timer.start()

    def _on_dither_changed(self, *_):
        self._update_threshold_state()
        self._on_change()

    def _update_threshold_state(self):
        show = self.dither_combo.currentData() == "threshold"
        self.threshold_box.setVisible(show)
        self.threshold_slider.setEnabled(show)

    def _save_settings(self):
        self.state.update_settings(self._collect_settings())
        self.saved_label.show()
        self._save_clear.start()

    def _reset_defaults(self):
        self._load_settings(dict(pb.DEFAULT_SETTINGS))
        self._save_settings()

    # ----------------------------------------------------------------- actions

    def _print_test(self):
        self.state.submit_test_page()
        self.refresh(force_jobs=True)

    def _feed(self):
        mm = float(self.manual_feed_spin.value())
        self.state.submit_feed(mm)
        self._show_notice(f"Feeding {mm:g} mm", 1800)
        self.refresh(force_jobs=True)

    def _copy(self, btn: QPushButton, text: str):
        QGuiApplication.clipboard().setText(text)
        old = btn.text()
        btn.setText("Copied")
        QTimer.singleShot(1100, lambda b=btn, o=old: b.setText(o))

    def _show_notice(self, msg: str, ms: int = 3500):
        self._notice = msg
        self._notice_until = time.time() + ms / 1000.0
        QTimer.singleShot(ms, self.refresh)

    def _reset_usb(self):
        self.usb_reset_btn.setEnabled(False)
        try:
            res = self.state.reset_usb()
        finally:
            self.usb_reset_btn.setEnabled(True)
        msg = res.get("message") or ("USB reset sent" if res.get("ok") else "USB reset failed")
        self._show_notice(msg)
        self._usb_sig = None
        self.refresh()

    # ------------------------------------------------------------------ status

    def _render_usb(self, usb: dict, backend: str, settings: dict | None = None):
        sig = (json.dumps(usb, sort_keys=True), backend, json.dumps(settings or {}, sort_keys=True))
        if sig == self._usb_sig:
            return
        self._usb_sig = sig
        st = settings or {}
        density_name = {None: "Auto", 0: "Light", 1: "Medium", 2: "Dark"}.get(st.get("density"), "Auto")
        dither_name = {"floyd": "Floyd–Steinberg", "bayer": "Bayer 8×8",
                       "threshold": "Threshold"}.get(st.get("dither"), "Floyd–Steinberg")
        parts = [f"Density: {density_name}", f"Dither: {dither_name}"]
        if st.get("dither") == "threshold":
            parts.append(f"Threshold {st.get('threshold', 128)}")
        if st.get("feed_after_print", True):
            parts.append(f"Feed after print: {float(st.get('feed_mm', 8.0)):g} mm")
        else:
            parts.append("Feed after print: Off")
        parts.append(f"Manual feed: {float(st.get('manual_feed_mm', 10.0)):g} mm")
        parts.append(f"Label mode: {'On' if st.get('label_mode') else 'Off'}")
        br, co = int(st.get("brightness", 0)), int(st.get("contrast", 0))
        parts.append(f"Brightness/Contrast: {br:+d}/{co:+d}" if (br or co) else "Brightness/Contrast: 0/0")
        self.usb_settings.setText("Active settings:  " + "  ·  ".join(parts))
        devices = usb.get("devices") or []
        dev = next((d for d in devices if d.get("is_peripage")), devices[0] if devices else None)
        if dev:
            name = dev.get("product") or dev.get("manufacturer") or "USB printer"
            if dev.get("is_peripage"):
                name += "  ✓"
            self.usb_title.setText(name)
            self.usb_title.setStyleSheet("font-weight: 700; font-size: 14px; color: #34d399; background: transparent;")
            parts = [f"{dev.get('vid')}:{dev.get('pid')}", f"Bus {dev.get('bus')} · Device {dev.get('address')}"]
            if dev.get("manufacturer"):
                parts.insert(0, dev["manufacturer"])
            if dev.get("serial"):
                parts.append(f"S/N {dev['serial']}")
            self.usb_detail.setText(" · ".join(parts))
        elif usb.get("error"):
            self.usb_title.setText("USB scan error")
            self.usb_title.setStyleSheet("font-weight: 700; font-size: 14px; color: #fbbf24; background: transparent;")
            self.usb_detail.setText(str(usb["error"]))
        else:
            self.usb_title.setText("No USB printer detected")
            self.usb_title.setStyleSheet("font-weight: 700; font-size: 14px; color: #9aa4b2; background: transparent;")
            if backend.startswith("file:"):
                self.usb_detail.setText(f"Dry-run output: {backend[5:]}")
            elif backend == "lp" or backend.startswith("lp:"):
                self.usb_detail.setText(f"Using device file backend: {backend}")
            else:
                self.usb_detail.setText("Connect the PeriPage A6 via USB and check device permissions.")
        bat = usb.get("battery")
        if isinstance(bat, (int, float)):
            pct = max(0, min(100, int(bat)))
            color = "#ef4444" if pct <= 15 else "#fbbf24" if pct <= 40 else "#34d399"
            self.battery_bar.setValue(pct)
            self.battery_bar.setStyleSheet(
                f"QProgressBar::chunk {{ background: {color}; border-radius: 3px; }}")
            self.battery_label.setText(f"{pct}%")
            self.battery_label.setStyleSheet(
                f"font-weight: 700; color: {color}; background: transparent; min-width: 34px;")
        else:
            self.battery_bar.setValue(0)
            self.battery_label.setText("—")
            self.battery_label.setStyleSheet(
                "font-weight: 700; background: transparent; min-width: 34px;")
        did = usb.get("device_id")
        self.device_id_label.setText(str(did) if did else "—")
        ps = usb.get("printer_status") or {}
        raw = ps.get("raw")
        if isinstance(raw, int):
            self.printer_status_label.setText(
                f"{ps.get('text') or 'Unknown'} · 0x{raw:02x}")
            color = "#34d399" if ps.get("ready") else "#ef4444"
        else:
            self.printer_status_label.setText("—")
            color = ""
        self.printer_status_label.setStyleSheet(
            f"font-weight: 700; background: transparent;{f' color: {color};' if color else ''}")

    def refresh(self, force_jobs: bool = False):
        st = self.state.get_status()
        self._render_usb(st.get("usb") or {}, str(st.get("backend") or ""), st.get("settings") or {})
        if self.ctrl.error:
            self._style_pill("Server error", "#ef4444", "#2a1215")
            self.server_label.setText(self.ctrl.error)
        elif time.time() < self._notice_until and self._notice:
            self.server_label.setText(self._notice)
            if st["busy"]:
                self._style_pill("Printing", "#fbbf24", "#2e2410")
            else:
                self._style_pill("Idle", "#34d399", "#10261d")
        elif st["busy"]:
            self._style_pill("Printing", "#fbbf24", "#2e2410")
            mdns = " · mDNS on" if st.get("mdns") else ""
            self.server_label.setText(f"Server active · port {self.state.port}{mdns}")
        else:
            self._style_pill("Idle", "#34d399", "#10261d")
            mdns = " · mDNS on" if st.get("mdns") else ""
            self.server_label.setText(f"Server active · port {self.state.port}{mdns}")

        jobs = st["jobs"]
        sig = tuple((j["id"], j["state"], j["pages"], j["error"]) for j in jobs)
        if not force_jobs and sig == self._job_sig:
            return
        self._job_sig = sig
        self.jobs_list.clear()
        if not jobs:
            item = QListWidgetItem("No jobs yet")
            item.setFlags(Qt.NoItemFlags)
            self.jobs_list.addItem(item)
            return
        for j in jobs[:6]:
            when = time.strftime("%H:%M", time.localtime(j["created"]))
            if j["state"] == 9:
                color = "#34d399"
                if j["pages"]:
                    detail = f"{j['pages']} page" + ("s" if j["pages"] != 1 else "")
                else:
                    detail = "done"
            elif j["state"] == 8:
                color = "#f87171"
                detail = (j["error"] or "aborted")[:60]
            elif j["state"] == 5:
                color = "#fbbf24"
                detail = "processing"
            else:
                color = "#9aa4b2"
                detail = "queued"
            item = QListWidgetItem(f"●  {j['name']} — {detail} · {when}")
            item.setForeground(QBrush(QColor(color)))
            self.jobs_list.addItem(item)

    def _style_pill(self, text: str, fg: str, bg: str):
        self.status_pill.setText(f"●  {text}")
        self.status_pill.setStyleSheet(f"background:{bg}; color:{fg};")


def run_ui(args):
    if pb.Image is None:
        print("Pillow is required: python3 -m pip install pillow", file=sys.stderr)
        sys.exit(2)
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.DEBUG if getattr(args, "verbose", False) else logging.INFO,
                            format="%(asctime)s %(levelname)s %(message)s")
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName("PeriPage A6")
    ctrl = Controller(args)
    ctrl.start()
    win = MainWindow(ctrl)
    win.show()
    try:
        return app.exec()
    finally:
        ctrl.stop()


def main():
    args = pb.build_arg_parser("PeriPage A6 desktop control panel").parse_args()
    if args.dry_run:
        args.backend = "file:" + args.dry_run
    sys.exit(run_ui(args))


if __name__ == "__main__":
    main()
