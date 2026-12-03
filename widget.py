#!/usr/bin/env python3
"""Compact desktop quota widget for the existing local CLI accounts."""
import argparse
import getpass
import zlib
import json
import math
import os
from pathlib import Path
import sys
import time
from datetime import datetime
from functools import lru_cache

WINDOWS = os.name == "nt"
if WINDOWS:
    import msvcrt
    import winreg
else:
    import fcntl

# This widget does no parallel numerical work; avoid NumPy/BLAS helper pools.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

# Wayland cannot position top-level windows; the pet and its bubble need global coordinates.
if sys.platform.startswith("linux") and os.environ.get("WAYLAND_DISPLAY") and os.environ.get("DISPLAY"):
    os.environ.setdefault("QT_QPA_PLATFORM", "xcb")

from PySide6.QtCore import Qt, QByteArray, QThread, Signal, QTimer, QEvent, QSettings, QUrl, QSize, QRect, QRectF, QPointF, QVariantAnimation, QEasingCurve, QProcess
from PySide6.QtGui import (QCursor, QDesktopServices, QFont, QFontMetricsF, QIcon, QColor, QPainter, QPen, QPalette, QPixmap,
                           QLinearGradient, QPainterPath)
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (QApplication, QWidget, QVBoxLayout, QHBoxLayout, QBoxLayout,
                               QLabel, QPushButton, QProgressBar, QScrollArea,
                               QFrame, QButtonGroup, QToolButton, QMenu, QSizeGrip,
                               QGraphicsDropShadowEffect, QGraphicsScene, QSlider, QWidgetAction,
                               QInputDialog, QMessageBox, QStackedWidget, QSizePolicy, QGridLayout, QSystemTrayIcon)

from providers import KINDS, PROVIDERS, QuotaError
from accounts import (AddAccountDialog, Login, confirm_remove, cleanup_pending, link as link_account,
                      load as load_accounts, logo_asset, remove_profile, save as save_accounts, unregister)
from calendar_panel import CalendarPanel
from todo import TodoPanel
from billing import BillingDialog, payment_summary, next_payment, list_price, parse_price, price_summary
from notifications import Notifications
from agent_activity import read_activity, ActivityTracker, claude_project
from agent_windows import XWindows
from pixel_pet import paint_computer, animation_row, display_row, DURATIONS, ANIMATION_NAMES
from html import escape


APP_NAME = "check AI"
APP_ID = "ai-quota-widget"
AUTOSTART_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

WEB_APPS = {
    "github": ("GitHub", "https://github.com/"),
}

# Per agent kind; cards are per registered account (see accounts.py).
SERVICES = {
    "codex": ("GPT / Codex", "ChatGPT 구독 · Codex 한도", "#74d9b3", "https://chatgpt.com/codex/settings/usage"),
    "claude": ("Claude Code", "세션·주간 잔여량", "#d97757", "https://claude.ai/settings/usage"),
    "antigravity": ("Antigravity", "모델 그룹별 사용한도", "#94b8ff", "https://antigravity.google/"),
    "copilot": ("GitHub Copilot", "크레딧·요청 잔여량", "#cfacff", "https://github.com/settings/copilot"),
    "cursor": ("Cursor", "한도 조회 미지원", "#c8c8d0", "https://cursor.com/dashboard"),
    "opencode": ("opencode", "한도 정보 없음", "#c8c8d0", "https://opencode.ai/"),
}

# "dark" is the neon theme (saved settings keep the key). "glow" is empty where nothing glows.
THEMES = {
    "dark": {"background": "#0a0908", "card": "#14110f", "sidebar": "#0e0c0a", "text": "#ffeede",
             "muted": "#b9a493", "track": "#2a211b", "control": "#1d1815",
             "selected": "#2c1e15", "border": "#2e251e", "warning": "#ffd166", "danger": "#ff6b72",
             "accent": "#ff8a3d", "accent_soft": "#2a180d", "glow": "#ff6a1a", "core": "#fff3e6",
             "codex": "#5fe3b8", "antigravity": "#8fb8ff", "copilot": "#cba6ff", "claude": "#ff9a6c",
             "cursor": "#e8dfd5", "opencode": "#d9cfc4"},
    "light": {"background": "#f2f2f7", "card": "#ffffff", "sidebar": "#eceef3", "text": "#1c1c1e",
              "muted": "#62626c", "track": "#e6e6ec", "control": "#e4e4eb",
              "selected": "#ffffff", "border": "#d3d3dd", "warning": "#a04a00", "danger": "#c62828",
              "accent": "#185ec7", "accent_soft": "#dfeaff", "glow": "", "core": "#1c1c1e",
              "codex": "#087e61", "antigravity": "#185ec7", "copilot": "#7b3bb4", "claude": "#a34224",
              "cursor": "#55555f", "opencode": "#55555f"},
}
# Thin geometric monoline letters for neon signs and numbers; Hangul falls back to Noto Sans CJK.
DISPLAY_FONTS = ["URW Gothic", "Ubuntu", "Noto Sans CJK KR", "Segoe UI", "Malgun Gothic"]
DISPLAY_CSS = ", ".join(f"'{name}'" for name in DISPLAY_FONTS)

PLAN_NAMES = {
    "claude": {"pro": "Pro", "max": "Max", "team": "Business / Team", "enterprise": "Enterprise"},
    "codex": {"free": "Free", "plus": "Plus", "pro": "Pro", "team": "Team",
              "business": "Business", "enterprise": "Enterprise", "edu": "Edu"},
    "copilot": {"free": "Copilot Free", "individual": "Copilot Pro",
                "individual_pro": "Copilot Pro+", "business": "Copilot Business",
                "enterprise": "Copilot Enterprise"},
}


def label(text, role=""):
    item = QLabel(text)
    item.setTextFormat(Qt.PlainText)
    item.setWordWrap(True)
    if role:
        item.setObjectName(role)
    return item


def risk_level(remaining):
    if remaining is None:
        return ""
    return "critical" if remaining <= 10 else "low" if remaining <= 20 else ""


def time_left(reset_at, now=None):
    if reset_at is None:
        return ""
    seconds = reset_at - (time.time() if now is None else now)
    if seconds <= 0:
        return "곧 초기화"
    minutes = math.ceil(seconds / 60)
    days, hours, mins = minutes // 1440, minutes % 1440 // 60, minutes % 60
    if days:
        return f"{days}일 {hours}시간 후" if hours else f"{days}일 후"
    if hours:
        return f"{hours}시간 {mins}분 후" if mins else f"{hours}시간 후"
    return f"{mins}분 후"


def reset_line(row, now=None):
    return " · ".join(v for v in (row.get("detail"), row["reset"], time_left(row.get("reset_at"), now)) if v)


def set_risk(item, level):
    if item.property("risk") != level:
        item.setProperty("risk", level)
        item.style().unpolish(item)
        item.style().polish(item)
        item.update()


def service_info(kind):
    """Display entry for an agent kind; an agent added to the activity reader later still gets a generic one."""
    return SERVICES.get(kind) or (str(kind or "에이전트"), "", "#c8c8d0", "")


def session_title(task):
    """Session name, else the Claude project folder, else the agent name."""
    title = task.get("title")
    if isinstance(title, str) and title.strip():
        return title.strip()
    folder = Path(str(task.get("target") or "")).parent.name
    # Linux folders start with "-" (/home/u), Windows ones with the drive (C:\Users -> C--Users).
    if task.get("agent") == "claude" and (folder.startswith("-") or folder[1:3] == "--"):
        # Claude names the folder after the working directory (/home/u/app -> -home-u-app).
        home = claude_project(str(Path.home()))
        name = (folder[len(home):] if folder.startswith(home) else folder).strip("-")
        if name:
            return name
    return service_info(task.get("agent"))[0]


def model_text(task):
    return " · ".join(str(v) for v in (task.get("model"), task.get("effort")) if v)


def subagent_text(agent):
    return " · ".join(str(v) for v in (agent.get("type") or "agent", agent.get("model"), agent.get("effort")) if v)


def todo_progress(task):
    todos = task.get("todos") or []
    return sum(item.get("status") == "completed" for item in todos), len(todos)


def theme_colors(widget):
    """Colors of the window a widget belongs to; dialogs and bubbles find it through their parents."""
    while widget is not None:
        if getattr(widget, "theme", None) in THEMES:
            return THEMES[widget.theme]
        widget = widget.parentWidget()
    return THEMES["dark"]


def mix(first, second, amount):
    a, b = QColor(first), QColor(second)
    return QColor.fromRgbF(*(x + (y - x) * amount for x, y in zip(a.getRgbF()[:3], b.getRgbF()[:3])))


def rgba(color, alpha):
    color = QColor(color)
    return f"rgba({color.red()},{color.green()},{color.blue()},{alpha})"


def glow_strokes(painter, path, color, strength=1.0):
    """Neon bloom without graphics effects: wide faint strokes under narrower brighter ones."""
    for width, alpha in ((14, 9), (8, 20), (4, 46)):
        halo = QColor(color)
        halo.setAlpha(round(alpha * strength))
        painter.strokePath(path, QPen(halo, width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))


def neon_tube(painter, path, color, width, strength=1.0):
    """Stroke a path as a lit tube: colored halo, colored body and a near-white core."""
    glow_strokes(painter, path, color, strength)
    painter.strokePath(path, QPen(QColor(color), width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    core = mix(color, "#ffffff", .7)
    core.setAlphaF(.85 * strength)
    painter.strokePath(path, QPen(core, max(1.0, width * .4), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))


def paint_edge_glow(painter, rect, radius, color, strength=1.0):
    """Neon edge inside a rounded frame: a bright line on the border and a halo spreading inward."""
    painter.setBrush(Qt.NoBrush)
    for inset, width, alpha in ((4, 6, 16), (2.5, 3.5, 36), (1, 1.6, 215)):
        line = QColor(color)
        line.setAlpha(round(alpha * strength))
        painter.setPen(QPen(line, width))
        painter.drawRoundedRect(QRectF(rect).adjusted(inset, inset, -inset, -inset), radius - inset, radius - inset)


@lru_cache(maxsize=2)
def surface_shadow(blur, dy, rgba):
    """Nine-slice window shadow, blurred once by QGraphicsDropShadowEffect's own filter; returns (pixmap, edge).

    A live effect on the surface re-blurred and repainted every child whenever any of them changed (each clock tick).
    The pixmap is the shadow of a small rounded surface, offset by (-blur, -blur); its middle row and column are
    far enough from the corners to be stretched to any surface size."""
    edge = 32 + 3 * blur + abs(dy)
    width = height = 2 * (edge - blur) + 1
    mask = QPixmap(width, height)
    mask.fill(Qt.transparent)
    p = QPainter(mask)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(Qt.black)
    p.drawRoundedRect(QRectF(0, 0, width, height), 32, 32)  # QFrame#surface border-radius
    p.end()
    scene = QGraphicsScene()
    effect = QGraphicsDropShadowEffect()
    effect.setBlurRadius(blur)
    effect.setColor(QColor(*rgba))
    # Push the shadow clear of its source, then keep only the shadow. The source must stay in the rendered
    # rect: the scene culls an item by its own bounds, not its effect's.
    far = height + 3 * blur
    effect.setOffset(0, dy + far)
    scene.addPixmap(mask).setGraphicsEffect(effect)
    image = QPixmap(width + 2 * blur, far + height + blur)
    image.fill(Qt.transparent)
    p = QPainter(image)
    scene.render(p, QRectF(image.rect()), QRectF(-blur, 0, image.width(), image.height()))
    p.end()
    return image.copy(0, far - blur, width + 2 * blur, height + 2 * blur), edge


def paint_surface_shadow(painter, rect, blur, dy, rgba):
    """Stretch the nine-slice shadow around a surface rect; the centre stays under the opaque surface."""
    image, edge = surface_shadow(blur, dy, rgba)
    outer = rect.adjusted(-blur, -blur, blur, blur)
    columns = ((0, edge, outer.left(), edge), (edge, 1, outer.left() + edge, outer.width() - 2 * edge),
               (edge + 1, edge, outer.right() + 1 - edge, edge))
    rows = ((0, edge, outer.top(), edge), (edge, 1, outer.top() + edge, outer.height() - 2 * edge),
            (edge + 1, edge, outer.bottom() + 1 - edge, edge))
    for sx, sw, tx, tw in columns:
        for sy, sh, ty, th in rows:
            if sw != 1 or sh != 1:
                painter.drawPixmap(QRect(tx, ty, tw, th), image, QRect(sx, sy, sw, sh))


@lru_cache(maxsize=32)
def logo_icon(path):
    return QIcon(path)


def draw_logo(p, rect, kind, colors, font, fill):
    """Logo tile: dark tile and white line logo in the neon theme, white tile in the light theme."""
    radius = rect.height() * .3
    p.setPen(QPen(QColor(colors["border"]), 1))
    p.setBrush(QColor(fill))
    p.drawRoundedRect(rect, radius, radius)
    asset = logo_asset(kind, bool(colors["glow"]))
    side = round(rect.width() * .64)
    target = QRect(round(rect.center().x() - side / 2), round(rect.center().y() - side / 2), side, side)
    if asset.exists():
        logo_icon(str(asset)).paint(p, target)
    else:
        font = QFont(font)
        font.setFamilies(DISPLAY_FONTS)
        font.setPixelSize(round(side * .8))
        p.setFont(font)
        p.setPen(QColor(colors.get(kind, colors["text"])))
        p.drawText(target, Qt.AlignCenter, str(kind or "?")[:1].upper())
    return radius


def paint_logo(self, event):
    colors = theme_colors(self)
    p = QPainter(self)
    p.setRenderHint(QPainter.Antialiasing)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    rect = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
    down = isinstance(self, QPushButton) and self.isDown()
    radius = draw_logo(p, rect, self.kind, colors, self.font(),
                       colors["selected"] if down else colors["control"] if colors["glow"] else "#ffffff")
    if self.hasFocus() and self.testAttribute(Qt.WA_KeyboardFocusChange):
        p.setPen(QPen(QColor(colors["accent"]), 1.5))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(rect.adjusted(1, 1, -1, -1), radius, radius)


class LogoBadge(QLabel):
    def __init__(self, kind, size):
        super().__init__()
        self.kind = kind
        self.setObjectName("badge")
        self.setFixedSize(size, size)

    paintEvent = paint_logo


class LogoButton(QPushButton):
    def __init__(self, kind, size):
        super().__init__()
        self.kind = kind
        self.setObjectName("badge")
        self.setFixedSize(size, size)

    paintEvent = paint_logo


class NeonSign(QWidget):
    """Custom painted neon-tube text: near-white core, orange edge and bloom; plain text in the light theme."""
    PAD = 6

    def __init__(self, text="", pixel=28, brand=False):
        super().__init__()
        self._text = ""
        self.brand = brand
        self.lit = 1.0
        # Kept apart from the widget font: the window stylesheet sets every widget's font size.
        self.sign_font = QFont()
        self.sign_font.setFamilies(DISPLAY_FONTS)
        self.sign_font.setPixelSize(pixel)
        self.sign_font.setWeight(QFont.Medium if brand else QFont.Normal)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.setText(text)

    def text(self):
        return self._text

    def setText(self, text):
        self._text = str(text)
        self.setAccessibleName(self._text)
        self.updateGeometry()
        self.update()

    def set_lit(self, value):
        self.lit = float(value)
        self.update()

    def sizeHint(self):
        metrics = QFontMetricsF(self.sign_font)
        return QSize(math.ceil(metrics.horizontalAdvance(self._text)) + 2 * self.PAD,
                     math.ceil(metrics.height()) + 2 * self.PAD)

    def minimumSizeHint(self):
        return self.sizeHint()

    def paintEvent(self, event):
        colors = theme_colors(self)
        metrics = QFontMetricsF(self.sign_font)
        path = QPainterPath()
        path.addText(self.PAD, (self.height() - metrics.height()) / 2 + metrics.ascent(), self.sign_font, self._text)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if not colors["glow"]:
            p.fillPath(path, QColor(colors["accent"] if self.brand else colors["text"]))
            return
        glow_strokes(p, path, QColor(colors["glow"]), self.lit)
        # An unlit tube is dim glass; the flicker fades it toward the bright core.
        p.fillPath(path, mix("#4a3326", colors["core"], self.lit))
        edge = QColor(colors["accent"])
        edge.setAlphaF(.55 * self.lit)
        p.strokePath(path, QPen(edge, .9))


class PlanBadge(QWidget):
    """Outlined plan pill that shortens its text instead of widening a narrow card."""
    def __init__(self):
        super().__init__()
        self._text = ""
        self.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)

    def badge_font(self):
        font = QFont(self.font())
        font.setPixelSize(10)
        font.setWeight(QFont.DemiBold)
        return font

    def text(self):
        return self._text

    def setText(self, text):
        self._text = str(text)
        self.setAccessibleName("플랜 " + self._text)
        self.updateGeometry()
        self.update()

    def sizeHint(self):
        metrics = QFontMetricsF(self.badge_font())
        return QSize(math.ceil(metrics.horizontalAdvance(self._text)) + 18, math.ceil(metrics.height()) + 6)

    def minimumSizeHint(self):
        return QSize(min(44, self.sizeHint().width()), self.sizeHint().height())

    def paintEvent(self, event):
        colors = theme_colors(self)
        accent = QColor(colors["accent"])
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
        fill, line = QColor(accent), QColor(accent)
        fill.setAlphaF(.09)
        line.setAlphaF(.5)
        p.setPen(QPen(line, 1))
        p.setBrush(fill)
        p.drawRoundedRect(rect, rect.height() / 2, rect.height() / 2)
        font = self.badge_font()
        p.setFont(font)
        p.setPen(accent)
        text = QFontMetricsF(font).elidedText(self._text, Qt.ElideRight, rect.width() - 14)
        p.drawText(rect.adjusted(7, 0, -7, 0), Qt.AlignCenter, text)


class GlowLabel(QLabel):
    """Single-line label with a neon halo in the neon theme; its color still comes from the stylesheet."""
    def paintEvent(self, event):
        colors = theme_colors(self)
        if colors["glow"] and self.text() not in ("", "—") and not self.property("muted"):
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            metrics, rect = QFontMetricsF(self.font()), QRectF(self.contentsRect())
            width = metrics.horizontalAdvance(self.text())
            align = self.alignment()
            x = (rect.right() - width if align & Qt.AlignRight else
                 rect.center().x() - width / 2 if align & Qt.AlignHCenter else rect.left())
            path = QPainterPath()
            path.addText(x, rect.center().y() - metrics.height() / 2 + metrics.ascent(), self.font(), self.text())
            # Risk-colored numbers glow in their own color; others in the neon orange.
            color = self.palette().color(QPalette.WindowText) if self.property("risk") else QColor(colors["glow"])
            glow_strokes(p, path, color, .75)
            p.end()
        super().paintEvent(event)


class NeonBar(QProgressBar):
    """Neon tube progress bar in the neon theme; the light theme keeps the stylesheet bar."""
    def __init__(self, height):
        super().__init__()
        self.setRange(0, 1000)
        self.setValue(0)
        self.setTextVisible(False)
        self.setFixedHeight(height)

    def fill_color(self, colors):
        risk = self.property("risk")
        if risk:
            return QColor(colors["danger" if risk == "critical" else "warning"])
        widget = self
        while widget is not None and not widget.property("service"):
            widget = widget.parentWidget()
        return QColor(colors.get(widget.property("service") if widget else "", colors["accent"]))

    def fill_rect(self, rect):
        span = (self.value() - self.minimum()) / max(1, self.maximum() - self.minimum())
        return QRectF(rect.left(), rect.top(), max(rect.height(), rect.width() * span), rect.height()) if span > 0 else None

    def paint_bloom(self, painter):
        """Soft light around the filled part, painted by the parent underneath this bar."""
        fill = self.fill_rect(QRectF(self.geometry()))
        if fill is None:
            return
        color = self.fill_color(theme_colors(self))
        painter.setPen(Qt.NoPen)
        for grow, alpha in ((7, 9), (4, 18), (2, 30)):
            halo = QColor(color)
            halo.setAlpha(alpha)
            painter.setBrush(halo)
            box = fill.adjusted(-grow, -grow, grow, grow)
            painter.drawRoundedRect(box, box.height() / 2, box.height() / 2)

    def paintEvent(self, event):
        colors = theme_colors(self)
        if not colors["glow"]:
            return super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        rect = QRectF(self.rect())
        radius = rect.height() / 2
        p.setBrush(QColor(colors["track"]))
        p.drawRoundedRect(rect, radius, radius)
        fill = self.fill_rect(rect)
        if fill is None:
            return
        color = self.fill_color(colors)
        body = QLinearGradient(fill.topLeft(), fill.topRight())
        body.setColorAt(0, mix(color, colors["card"], .45))
        body.setColorAt(1, color)
        p.setBrush(body)
        p.drawRoundedRect(fill, radius, radius)
        core = mix(color, "#ffffff", .6)
        core.setAlphaF(.8)
        p.setPen(QPen(core, max(1.0, rect.height() / 3), Qt.SolidLine, Qt.RoundCap))
        y = rect.center().y()
        p.drawLine(QPointF(fill.left() + radius, y), QPointF(fill.right() - radius, y))


class GlowFrame(QFrame):
    """Styled frame with a neon edge while hovered or focused; bars directly inside get a soft bloom."""
    radius = 16

    def enterEvent(self, event):
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self.update()

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self.update()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.update()

    def lit(self):
        return self.underMouse() or self.hasFocus()

    def paintEvent(self, event):
        super().paintEvent(event)
        colors = theme_colors(self)
        if not colors["glow"]:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        for bar in self.findChildren(NeonBar, "", Qt.FindDirectChildrenOnly):
            if bar.isVisible():
                bar.paint_bloom(p)
        if self.lit():
            glow = colors["warning"] if self.property("waiting") else colors["accent"]
            paint_edge_glow(p, QRectF(self.rect()), self.radius, QColor(glow))


class AddTile(QPushButton):
    """Dashed neon outline tile that adds an agent account."""
    def __init__(self, text="에이전트 추가"):
        super().__init__(text)
        self.setObjectName("addTile")
        self.setAccessibleName("에이전트 추가")
        self.setToolTip("AI 에이전트 계정 추가")
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumHeight(64)

    def enterEvent(self, event):
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self.update()

    def paintEvent(self, event):
        colors = theme_colors(self)
        lit = self.underMouse() or self.hasFocus() or self.isDown()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5)
        accent = QColor(colors["accent"])
        fill = QColor(accent)
        fill.setAlpha(22 if lit else 8)
        line = QColor(accent)
        line.setAlpha(235 if lit else 150)
        pen = QPen(line, 1.4)
        pen.setDashPattern([4, 3])
        p.setPen(pen)
        p.setBrush(fill)
        p.drawRoundedRect(rect, 18, 18)
        font = QFont(self.font())
        font.setPixelSize(13)
        font.setWeight(QFont.DemiBold)
        width = QFontMetricsF(font).horizontalAdvance(self.text())
        left, middle = rect.center().x() - (width + 26) / 2, rect.center().y()
        plus = QPainterPath(QPointF(left + 8, middle - 7))
        plus.lineTo(left + 8, middle + 7)
        plus.moveTo(left + 1, middle)
        plus.lineTo(left + 15, middle)
        if colors["glow"]:
            neon_tube(p, plus, accent, 2.2, 1.0 if lit else .7)
        else:
            p.strokePath(plus, QPen(accent, 2.2, Qt.SolidLine, Qt.RoundCap))
        p.setFont(font)
        p.setPen(QColor(colors["core"] if colors["glow"] else colors["accent"]))
        p.drawText(QRectF(left + 26, rect.top(), width + 4, rect.height()), Qt.AlignVCenter | Qt.AlignLeft, self.text())


def account_title(account):
    return account["label"] or service_info(account["kind"])[0]


def nearest_reset(rows, now=None):
    now = time.time() if now is None else now
    upcoming = [row for row in rows if isinstance(row.get("reset_at"), (int, float)) and row["reset_at"] > now]
    return min(upcoming, key=lambda row: row["reset_at"], default=None)


def motion_curve():
    curve = QEasingCurve(QEasingCurve.BezierSpline)
    curve.addCubicBezierSegment(QPointF(0.23, 1), QPointF(0.32, 1), QPointF(1, 1))
    return curve


class PageFade(QWidget):
    """Fade the previous snapshot without nesting graphics effects under the window shadow."""
    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.snapshot = QPixmap()
        self.progress = 1.0
        self.hide()

    def opacity(self):
        return self.progress

    def setOpacity(self, value):
        self.progress = float(value)
        self.setVisible(self.progress < 1.0)
        if self.progress >= 1.0:
            self.snapshot = QPixmap()
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setOpacity(1.0 - self.progress)
        painter.drawPixmap(0, 0, self.snapshot)


class FoldTransition(QWidget):
    """Input-transparent snapshot reveals toward the circle without relaying out live UI."""
    def __init__(self, owner):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                         | Qt.WindowTransparentForInput | Qt.WindowDoesNotAcceptFocus)
        self.owner = owner
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.motion = QVariantAnimation(self)
        self.motion.setDuration(200)
        self.motion.setEasingCurve(motion_curve())
        self.motion.valueChanged.connect(self.advance)
        self.motion.finished.connect(self.finish)
        self.progress = 1.0

    def begin(self, snapshot, large_rect, small_rect, expanding):
        self.snapshot = snapshot
        self.large = QRectF(large_rect)
        self.small = QRectF(small_rect)
        self.expanding = expanding
        self.setGeometry(large_rect.united(small_rect))
        self.owner.setWindowOpacity(0)
        if expanding:
            # The revealed window stays invisible until finish(); a double-click must not reach it.
            self.owner.windowHandle().installEventFilter(self)
        self.motion.setStartValue(0.0)
        self.motion.setEndValue(1.0)
        self.progress = 0.0
        self.show()
        self.motion.start()

    def advance(self, value):
        self.progress = float(value)
        self.update()

    def finish(self):
        self.motion.stop()
        if self.owner.windowHandle():
            self.owner.windowHandle().removeEventFilter(self)
        self.hide()
        self.snapshot = QPixmap()
        self.owner.setWindowOpacity(1.0 if self.owner.collapsed else 1 - self.owner.opacity_slider.value() / 100)

    def eventFilter(self, watched, event):
        return event.type() in (QEvent.MouseButtonPress, QEvent.MouseButtonRelease, QEvent.MouseButtonDblClick,
                                QEvent.MouseMove, QEvent.Wheel)

    def paintEvent(self, event):
        amount = self.progress if self.expanding else 1 - self.progress
        origin = QPointF(self.pos())
        rect = QRectF(self.small.topLeft() + (self.large.topLeft() - self.small.topLeft()) * amount,
                      self.small.size() + (self.large.size() - self.small.size()) * amount)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        clip = QPainterPath()
        clip.addRoundedRect(rect.translated(-origin), 28, 28)
        p.setClipPath(clip)
        p.setOpacity((.7 + .3 * amount) * (1 - self.owner.opacity_slider.value() / 100))
        p.drawPixmap(self.large.translated(-origin), self.snapshot, QRectF(self.snapshot.rect()))


class AppIconButton(QToolButton):
    """Native accessible button; only its painted icon scales, never the layout."""
    def __init__(self, page, owner):
        super().__init__(owner)
        self.page = page
        self.owner = owner
        self.scale = 1.0
        self.pointer_activation = False
        self.colors = THEMES["dark"]
        self.setFixedSize(100, 104)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.motion = QVariantAnimation(self)
        self.motion.setDuration(160)
        self.motion.setEasingCurve(motion_curve())
        self.motion.valueChanged.connect(self.set_scale)

    def set_scale(self, value):
        self.scale = float(value)
        self.update()

    def animate_scale(self, target):
        self.motion.stop()
        if self.owner.reduce_motion.isChecked():
            self.set_scale(1.0)
            return
        self.motion.setStartValue(self.scale)
        self.motion.setEndValue(target)
        self.motion.start()

    def enterEvent(self, event):
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self.update()

    def mousePressEvent(self, event):
        super().mousePressEvent(event)
        if self.isDown():
            self.animate_scale(0.97)

    def mouseReleaseEvent(self, event):
        self.pointer_activation = True
        super().mouseReleaseEvent(event)
        self.pointer_activation = False
        self.animate_scale(1.0)

    def glyph(self):
        """The icon's line art for the neon theme, with its tube color token."""
        path = QPainterPath()
        if self.page == "quota":
            for x, top in ((34, 45), (50, 34), (66, 23)):
                path.moveTo(x, top)
                path.lineTo(x, 55)
            return path, "accent", 5
        if self.page == "calendar":
            path.addRoundedRect(QRectF(29, 24, 42, 36), 7, 7)
            for x in (40, 60):
                path.moveTo(x, 19)
                path.lineTo(x, 28)
            font = QFont(self.font())
            font.setFamilies(DISPLAY_FONTS)
            font.setPixelSize(19)
            day = str(datetime.now().day)
            path.addText(50 - QFontMetricsF(font).horizontalAdvance(day) / 2, 52, font, day)
            return path, "antigravity", 1.6
        if self.page == "todo":
            for y in (29, 41, 53):
                path.moveTo(31, y)
                path.lineTo(34, y + 3)
                path.lineTo(39, y - 3)
                path.moveTo(46, y)
                path.lineTo(69, y)
            return path, "codex", 3
        path.moveTo(32, 33)
        path.lineTo(32, 23)
        path.lineTo(41, 27)
        path.cubicTo(47, 25, 53, 25, 59, 27)
        path.lineTo(68, 23)
        path.lineTo(68, 33)
        path.cubicTo(74, 47, 62, 51, 55, 51)
        path.cubicTo(58, 53, 58, 57, 58, 62)
        path.lineTo(43, 62)
        path.cubicTo(43, 57, 43, 53, 46, 51)
        path.cubicTo(33, 51, 27, 43, 32, 33)
        path.moveTo(45, 56)
        path.cubicTo(31, 59, 35, 48, 28, 48)
        return path, "copilot", 2.2

    def paint_neon(self, p, box):
        lit = self.underMouse() or self.isDown() or self.isChecked()
        p.setPen(QPen(QColor(self.colors["accent"] if lit else self.colors["border"]), 1))
        p.setBrush(QColor(self.colors["card"]))
        p.drawRoundedRect(box, 16, 16)
        path, token, width = self.glyph()
        neon_tube(p, path, QColor(self.colors[token]), width, 1.0 if lit else .8)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.translate(50, 40)
        p.scale(self.scale, self.scale)
        p.translate(-50, -40)
        box = QRectF(18, 8, 64, 64)
        if self.colors["glow"]:
            self.paint_neon(p, box)
        else:
            self.paint_tile(p, box)
        if self.hasFocus() and self.testAttribute(Qt.WA_KeyboardFocusChange):
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(self.colors["accent"]), 2, Qt.DashLine))
            p.drawRoundedRect(box.adjusted(-4, -4, 4, 4), 20, 20)
        p.resetTransform()
        font = QFont(self.font())
        font.setPixelSize(12)
        font.setWeight(QFont.Medium)
        p.setFont(font)
        p.setPen(QColor(self.colors["text"]))
        p.drawText(QRectF(0, 81, 100, 20), Qt.AlignCenter, self.text())

    def paint_tile(self, p, box):
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, 35))
        p.drawRoundedRect(box.translated(0, 3), 16, 16)
        gradient = QLinearGradient(18, 8, 82, 72)
        gradient.setColorAt(0, QColor("#59c4ff" if self.page == "quota" else "#ffffff"))
        gradient.setColorAt(1, QColor("#2858df" if self.page == "quota" else "#e9edf5"))
        if self.page == "github":
            gradient.setColorAt(0, QColor("#39414b"))
            gradient.setColorAt(1, QColor("#15191e"))
        elif self.page == "todo":
            gradient.setColorAt(0, QColor("#65dccd"))
            gradient.setColorAt(1, QColor("#168b9e"))
        p.setBrush(gradient)
        p.drawRoundedRect(box, 16, 16)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 65), 1))
        p.drawRoundedRect(box.adjusted(.5, .5, -.5, -.5), 16, 16)
        if self.page == "quota":
            p.setPen(QPen(QColor("#ffffff"), 6, Qt.SolidLine, Qt.RoundCap))
            for x, top in ((34, 45), (50, 34), (66, 23)):
                p.drawLine(x, top, x, 55)
        elif self.page == "calendar":
            font = QFont(self.font())
            font.setPixelSize(10)
            font.setBold(True)
            p.setFont(font)
            p.setPen(QColor("#d52c3d"))
            p.drawText(QRectF(18, 15, 64, 16), Qt.AlignCenter, "오늘")
            font.setPixelSize(32)
            font.setWeight(QFont.Medium)
            p.setFont(font)
            p.setPen(QColor("#202127"))
            p.drawText(QRectF(18, 28, 64, 39), Qt.AlignCenter, str(datetime.now().day))
        elif self.page == "todo":
            p.setPen(QPen(QColor("#ffffff"), 3, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            for y in (29, 41, 53):
                p.drawLine(31, y, 34, y + 3)
                p.drawLine(34, y + 3, 39, y - 3)
                p.drawLine(46, y, 69, y)
        elif self.page == "github":
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#ffffff"))
            cat = QPainterPath()
            cat.moveTo(32, 33)
            cat.lineTo(32, 23)
            cat.lineTo(41, 27)
            cat.cubicTo(47, 25, 53, 25, 59, 27)
            cat.lineTo(68, 23)
            cat.lineTo(68, 33)
            cat.cubicTo(74, 47, 62, 51, 55, 51)
            cat.cubicTo(58, 53, 58, 57, 58, 62)
            cat.lineTo(43, 62)
            cat.cubicTo(43, 57, 43, 53, 46, 51)
            cat.cubicTo(33, 51, 27, 43, 32, 33)
            p.drawPath(cat)
            p.setPen(QPen(QColor("#ffffff"), 4, Qt.SolidLine, Qt.RoundCap))
            tail = QPainterPath(QPointF(45, 56))
            tail.cubicTo(31, 59, 35, 48, 28, 48)
            p.drawPath(tail)
        if self.isDown():
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, 25))
            p.drawRoundedRect(box, 16, 16)


class CircleButton(AppIconButton):
    """Share the app icons' interruptible press feedback and native button behavior."""
    def __init__(self, owner, compact=False):
        super().__init__("circle", owner)
        self.compact = compact
        self.drag_start = None
        self.dragging = False
        self.setFixedSize(28 if compact else 44, 28 if compact else 44)

    def mousePressEvent(self, event):
        if not self.compact and event.button() == Qt.LeftButton:
            self.owner.fold_transition.finish()
            self.drag_start = event.globalPosition().toPoint()
            self.drag_last = self.drag_start
            self.drag_origin = self.owner.pos()
            self.dragging = False
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.drag_start is not None and event.buttons() & Qt.LeftButton:
            delta = event.globalPosition().toPoint() - self.drag_start
            if delta.manhattanLength() >= QApplication.startDragDistance():
                self.dragging = True
            if self.dragging:
                step = event.globalPosition().toPoint() - self.drag_last
                if abs(step.x()) >= 4:
                    self.drag_left = step.x() < 0
                self.drag_last = event.globalPosition().toPoint()
                self.setDown(False)
                self.animate_scale(1.0)
                position = self.drag_origin + delta
                screen = QApplication.screenAt(event.globalPosition().toPoint()) or self.owner.screen()
                area = screen.availableGeometry()
                position.setX(max(area.left(), min(position.x(), area.right() - self.owner.width() + 1)))
                position.setY(max(area.top(), min(position.y(), area.bottom() - self.owner.height() + 1)))
                self.owner.move(position)
                event.accept()
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self.drag_start = None
        if self.dragging:
            self.dragging = False
            self.setDown(False)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        center = self.width() / 2
        p.translate(center, center)
        p.scale(self.scale, self.scale)
        radius = center - 3
        rect = QRectF(-radius, -radius, radius * 2, radius * 2)
        colors = theme_colors(self)
        if colors["glow"]:
            # A small neon ring with a lit dash.
            p.setPen(QPen(QColor(colors["accent"] if self.underMouse() or self.isDown() else colors["border"]), 1.2))
            p.setBrush(QColor(colors["selected"] if self.isDown() else colors["control"]))
            p.drawEllipse(rect)
            dash = QPainterPath(QPointF(-3.5, 0))
            dash.lineTo(3.5, 0)
            neon_tube(p, dash, QColor(colors["accent"]), 1.8, .8)
            if self.hasFocus() and self.testAttribute(Qt.WA_KeyboardFocusChange):
                p.setPen(QPen(QColor(colors["accent"]), 1.5))
                p.setBrush(Qt.NoBrush)
                p.drawEllipse(rect.adjusted(-1.5, -1.5, 1.5, 1.5))
            return
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, 35))
        p.drawEllipse(rect.translated(0, 2))
        fill = QLinearGradient(0, -radius, 0, radius)
        fill.setColorAt(0, QColor("#ffffff"))
        fill.setColorAt(1, QColor("#dfe5ed" if self.isDown() else "#edf0f5"))
        p.setBrush(fill)
        p.setPen(QPen(QColor("#bac3cf"), 1))
        p.drawEllipse(rect)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor("#ffffff"), 1))
        p.drawEllipse(rect.adjusted(1.5, 1.5, -1.5, -1.5))
        p.setPen(QPen(QColor("#65748b"), 1.6, Qt.SolidLine, Qt.RoundCap))
        if self.compact:
            p.drawLine(QPointF(-3, 0), QPointF(3, 0))
        else:
            p.drawRoundedRect(QRectF(-5, -5, 10, 10), 2, 2)
        if self.hasFocus() and self.testAttribute(Qt.WA_KeyboardFocusChange):
            p.setPen(QPen(QColor("#007aff"), 1.5))
            p.drawEllipse(rect.adjusted(-1.5, -1.5, 1.5, 1.5))


BUBBLE_WIDTH = 316
FINISHED = ('done', 'completed', 'failed', 'cancelled')


def elapsed_text(task):
    minutes, seconds = divmod(int(task.get('elapsed') or 0), 60)
    text = (f'{minutes // 60}시간 {minutes % 60}분' if minutes >= 60 else
            f'{minutes}분 {seconds:02d}초' if minutes else f'{seconds}초')
    return ('감지 후 ' if task.get('estimated') else '') + text + ' 경과'


def activity_row(task, show_models):
    """What one session row of the pet's activity bubble shows."""
    key = task.get('agent')
    title = session_title(task)
    if key == 'codex' and title == service_info(key)[0]:
        title = 'Codex'
    helpers = [agent for agent in task.get('subagents') or () if isinstance(agent, dict)]
    busy = sum(agent.get('status') not in FINISHED for agent in helpers)
    status = task.get('status')
    pill = ({'waiting': '승인 대기', 'done': '완료', 'failed': '실패'}.get(status)
            or (f'서브 {busy}개' if busy else '작업 중'))
    done, total = todo_progress(task)
    current = task.get('current_task')
    chips = []
    if show_models:
        groups = {}
        for agent in helpers:
            model = " ".join(str(v) for v in (agent.get('model'), agent.get('effort')) if v)
            text = " · ".join(v for v in (str(agent.get('type') or 'agent'), model) if v)
            groups[text] = groups.get(text, 0) + 1
        chips = [text + (f' ×{count}' if count > 1 else '') for text, count in list(groups.items())[:3]]
        hidden = sum(list(groups.values())[3:])
        if hidden:
            chips.append(f'+{hidden}')
    return dict(id=task.get('id'), kind=key, title=title, status=status, pill=pill,
                current=f'▸ {current}' if current else str(task.get('label') or ''), done=done, total=total,
                model=model_text(task) if show_models else '', chips=chips, elapsed=elapsed_text(task))


def row_state_color(row, colors):
    status = row['status']
    return colors['warning'] if status == 'waiting' else colors['danger'] if status == 'failed' \
        else colors['codex'] if status == 'done' else colors['accent']


def desktop_entry(python, script):
    """Autostart entry running this checkout; Exec arguments quoted per the Desktop Entry spec."""
    def string(value):
        return str(value).replace("\\", "\\\\")

    def arg(value):
        quoted = "".join("\\" + c if c in '"`$\\' else c for c in str(value))
        return string('"' + quoted + '"').replace("%", "%%")

    return ("[Desktop Entry]\nType=Application\nName=check AI\n"
            "Comment=Codex, Antigravity, GitHub Copilot 남은 사용한도\n"
            f"Exec={arg(python)} -E {arg(script)}\nPath={string(script.parent)}\n"
            "Icon=utilities-system-monitor\nTerminal=false\nCategories=Utility;\nStartupNotify=false\n")


class PetBubble(QWidget):
    """Speech bubble beside the folded pet: painted agent sessions, or the hover summary label.

    It never takes focus from the desktop. Background opacity (pet/bubble_opacity) only fades the fills,
    so text and neon lines stay fully readable."""
    def __init__(self, pet):
        super().__init__(pet, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setMouseTracking(True)
        self.on_right = True
        self.tail_y = 40
        self.waiting = False
        self.rows = []
        self.extra = 0
        self.footer = None
        self.hover = None
        self.placement_anchor = None
        self.placement_area = None
        self.cache = None  # static bubble; dropped on content, hover, theme, opacity, size or placement changes
        self.pulse_timer = QTimer(self)
        self.pulse_timer.setInterval(90)
        self.pulse_timer.timeout.connect(self.pulse_tick)
        base = QFont(self.font())
        self.fonts = {}
        for name, size, weight in (("head", 12, QFont.Bold), ("title", 12, QFont.DemiBold), ("body", 11, QFont.Normal),
                                   ("small", 10, QFont.Normal), ("pill", 10, QFont.DemiBold)):
            font = QFont(base)
            font.setPixelSize(size)
            font.setWeight(weight)
            self.fonts[name] = font
        self.metrics = {name: QFontMetricsF(font) for name, font in self.fonts.items()}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 21, 22, 23)
        self.text = QLabel(self)
        self.text.setTextFormat(Qt.RichText)
        self.text.setTextInteractionFlags(Qt.NoTextInteraction)
        self.text.setWordWrap(True)
        self.text.setFixedWidth(214)
        layout.addWidget(self.text)

    def owner(self):
        return self.parentWidget().owner

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self.set_hover(None)
        QTimer.singleShot(160, self.parentWidget().restore_activity)

    def hit(self, pos):
        for index, row in enumerate(self.rows):
            if row['rect'].contains(pos):
                return index
        return 'more' if self.footer is not None and self.footer.contains(pos) else None

    def set_hover(self, target):
        if target != self.hover:
            self.hover = target
            self.setCursor(Qt.PointingHandCursor if target is not None else Qt.ArrowCursor)
            self.invalidate()

    def invalidate(self):
        self.cache = None
        self.update()

    def mouseMoveEvent(self, event):
        self.set_hover(self.hit(event.position()))
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            target = self.hit(event.position())
            tasks = self.owner().agent_activity
            if target == 'more':
                self.owner().open_activity(None)
            elif target is not None:
                self.owner().open_activity(self.rows[target]['id'])
            elif len(tasks) == 1:
                self.owner().open_activity(tasks[0].get('id'))
        super().mouseReleaseEvent(event)

    def present(self, pet, tasks=None):
        """Show the summary label (tasks None) or the painted rows of up to four agent sessions."""
        owner = pet.owner
        colors = THEMES[owner.theme]
        self.hover = None
        if tasks is None:
            self.rows, self.extra, self.footer, self.waiting = [], 0, None, False
            if getattr(self, "presentation_style", None) != owner.theme:
                self.presentation_style = owner.theme
                self.text.setStyleSheet(f"background: transparent; color: {colors['text']}; font-size: 11px;")
            text = owner.pet_summary()
            if self.text.isHidden() or self.text.text() != text:
                self.text.setText(text)
                self.text.show()
                self.adjustSize()
            self.setAccessibleDescription(self.text.text())
        else:
            show_models = owner.settings.value("pet/show_models", True, type=bool)
            self.rows = [activity_row(task, show_models) for task in tasks[:4]]
            self.extra = max(0, len(tasks) - 4)
            self.counts = (sum(t.get('status') == 'running' for t in tasks), sum(t.get('status') == 'waiting' for t in tasks))
            self.waiting = bool(self.counts[1])
            self.text.hide()
            self.layout().activate()  # drop the summary label's minimum height before shrinking
            self.resize(BUBBLE_WIDTH, self.layout_rows())
            self.setAccessibleDescription("\n".join(
                " · ".join(v for v in (row['title'], row['pill'], row['current'], row['model'], *row['chips'], row['elapsed']) if v)
                for row in self.rows))
        # Place it while hidden: showing first would flash the previous position.
        self.reposition()
        self.show()
        self.sync_pulse()

    def layout_rows(self):
        """Card, pill and chip rectangles of the rows; returns the bubble height."""
        m = self.metrics
        left, right = 26, BUBBLE_WIDTH - 24
        y = 8 + 14 + 18 + 11
        for row in self.rows:
            top = y
            text_x = left + 9 + 28 + 10
            text_right = right - 10
            pill = m['pill'].horizontalAdvance(row['pill']) + 24
            row['pill_rect'] = QRectF(text_right - pill, top + 9, pill, 18)
            row['title_rect'] = QRectF(text_x, top + 9, text_right - pill - 6 - text_x, 18)
            row['current_rect'] = QRectF(text_x, top + 30, text_right - text_x, 16)
            y = top + 46
            if row['total']:
                row['bar_rect'] = QRectF(text_x, y + 4, text_right - text_x, 3)
                y += 7
            chips, x, line = [], text_x, y + 7
            for text, main in ([(row['model'], True)] if row['model'] else []) + [(text, False) for text in row['chips']]:
                text = m['small'].elidedText(text, Qt.ElideRight, text_right - text_x - 14)
                width = m['small'].horizontalAdvance(text) + 14
                if x > text_x and x + width > text_right:
                    x, line = text_x, line + 22
                chips.append((QRectF(x, line, width, 18), text, main))
                x += width + 5
            row['chips_placed'] = chips
            if chips:
                y = line + 18
            row['elapsed_rect'] = QRectF(text_x, y + 4, text_right - text_x, 15)
            y += 4 + 15 + 9
            row['rect'] = QRectF(left, top, right - left, y - top)
            y += 6
        self.footer = None
        if self.extra:
            self.footer = QRectF(left, y, right - left, 24)
            y += 24 + 6
        return round(y - 6 + 14 + 8)

    def sync_pulse(self):
        """The waiting dots breathe only while a waiting row is on screen and motion is allowed."""
        if (self.isVisible() and any(row['status'] == 'waiting' for row in self.rows)
                and not self.owner().reduce_motion.isChecked()):
            self.pulse_timer.start()
        else:
            self.pulse_timer.stop()

    def pulse_tick(self):
        for row in self.rows:
            if row['status'] == 'waiting':
                self.update(row['pill_rect'].adjusted(-2, -6, 0, 6).toRect())

    def hideEvent(self, event):
        self.pulse_timer.stop()
        super().hideEvent(event)

    def reposition(self):
        pet = self.parentWidget()
        anchor = pet.mapToGlobal(pet.rect().center())
        screen = QApplication.screenAt(anchor) or pet.screen()
        area = screen.availableGeometry().adjusted(8, 8, -8, -8)
        self.on_right = anchor.x() + 54 + self.width() <= area.right()
        x = anchor.x() + 54 if self.on_right else anchor.x() - 54 - self.width()
        y = max(area.top(), min(anchor.y() - 40, area.bottom() - self.height() + 1))
        self.placement_anchor, self.placement_area = anchor, area
        self.tail_y = max(28, min(anchor.y() - y, self.height() - 28))
        self.move(max(area.left(), min(x, area.right() - self.width() + 1)), y)
        self.invalidate()

    def paintEvent(self, event):
        ratio = self.devicePixelRatioF()
        size = self.size() * ratio
        if self.cache is None or self.cache.size() != size or self.cache.devicePixelRatioF() != ratio:
            self.cache = QPixmap(size)
            self.cache.setDevicePixelRatio(ratio)
            self.cache.fill(Qt.transparent)
            painter = QPainter(self.cache)
            self.paint_static(painter)
            painter.end()
        p = QPainter(self)
        p.drawPixmap(0, 0, self.cache)
        if self.rows:
            self.paint_dots(p)

    def paint_dots(self, p):
        """Status pill dots, drawn over the cached bubble; a waiting dot breathes while the pulse timer runs."""
        colors = THEMES[self.owner().theme]
        neon = bool(colors["glow"])
        level = .5 + .5 * math.sin(time.monotonic() * math.tau / 1.6)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        for row in self.rows:
            state = QColor(row_state_color(row, colors))
            lit = level if row['status'] == 'waiting' and self.pulse_timer.isActive() else 1.0
            dot = QPointF(row['pill_rect'].left() + 10, row['pill_rect'].center().y())
            if neon:
                for radius, alpha in ((6.5, 34), (4.5, 70)):
                    state.setAlpha(round(alpha * (.35 + .65 * lit)))
                    p.setBrush(state)
                    p.drawEllipse(dot, radius, radius)
            state.setAlpha(round(150 + 105 * lit))
            p.setBrush(state)
            p.drawEllipse(dot, 2.8, 2.8)

    def paint_static(self, p):
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        body = QRectF(12, 8, self.width() - 22, self.height() - 16)
        owner = self.owner()
        colors = THEMES[owner.theme]
        opacity = owner.bubble_opacity / 100
        path = QPainterPath()
        path.addRoundedRect(body, 16, 16)
        tail = QPainterPath()
        x = body.left() if self.on_right else body.right()
        tip = 4 if self.on_right else self.width() - 4
        tail.moveTo(x, self.tail_y - 6)
        tail.lineTo(tip, self.tail_y)
        tail.lineTo(x, self.tail_y + 6)
        tail.closeSubpath()
        path = path.united(tail)
        fill = QColor(colors['card'])
        fill.setAlphaF(opacity)
        if colors["glow"]:
            # Neon outline: halo first, then the dark body covers its inner half, then the bright tube line.
            neon = QColor(colors['warning'] if self.waiting else colors['accent'])
            glow_strokes(p, path, neon, .8)
            p.setPen(Qt.NoPen)
            p.setBrush(fill)
            p.drawPath(path)
            neon.setAlpha(225)
            p.setPen(QPen(neon, 1.3))
            p.setBrush(Qt.NoBrush)
            p.drawPath(path)
        else:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, round(45 * opacity)))
            # Only the part outside the body: a faded body must not show a dark slab through it.
            p.drawPath(path.translated(0, 3).subtracted(path))
            p.setPen(QPen(QColor(colors['warning'] if self.waiting else colors['border']), 1.5 if self.waiting else 1))
            p.setBrush(fill)
            p.drawPath(path)
        if self.rows:
            self.paint_rows(p, colors, opacity)

    def paint_rows(self, p, colors, opacity):
        neon = bool(colors["glow"])
        m = self.metrics
        left, right = 26, BUBBLE_WIDTH - 24

        def tint(color, alpha):
            color = QColor(color)
            color.setAlpha(round(alpha))
            return color

        def text(rect, value, font, color, align=Qt.AlignLeft | Qt.AlignVCenter, elide=True):
            p.setFont(self.fonts[font])
            p.setPen(QColor(color))
            p.drawText(rect, align, m[font].elidedText(value, Qt.ElideRight, rect.width()) if elide else value)

        # Header: neon title, then running/waiting counts with their dots on the right.
        head = QRectF(left + 2, 22, right - left - 4, 18)
        title = "에이전트 작업"
        text(head, title, "head", colors['accent'], elide=False)
        count_x = head.left() + m['head'].horizontalAdvance(title)
        text(QRectF(count_x, head.top(), 40, 18), f" · {len(self.rows) + self.extra}", "head", colors['text'], elide=False)
        x = head.right()
        for count, word, color in ((self.counts[1], "대기", colors['warning']), (self.counts[0], "실행", colors['accent'])):
            if not count:
                continue
            label_text = f"{word} {count}"
            width = m['small'].horizontalAdvance(label_text)
            text(QRectF(x - width, head.top(), width, 18), label_text, "small", colors['muted'], elide=False)
            x -= width + 10
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(color))
            p.drawEllipse(QPointF(x + 4, head.center().y()), 2.6, 2.6)
            x -= 10
        line = QLinearGradient(left, 0, right, 0)
        line.setColorAt(0, tint(colors['accent'], 150 if neon else 90))
        line.setColorAt(1, tint(colors['accent'], 0))
        p.fillRect(QRectF(left + 2, 45, right - left - 4, 1), line)

        for index, row in enumerate(self.rows):
            rect = row['rect']
            hover = index == self.hover
            state = row_state_color(row, colors)
            if neon:
                card = tint(colors['accent'], (30 if hover else 14) * max(opacity, .6))
                border = tint(state if row['status'] == 'waiting' else colors['accent'], 130 if hover else 60 if row['status'] == 'waiting' else 38)
            else:
                card = tint(colors['accent_soft'] if hover else colors['background'], 255 * opacity)
                border = tint(colors['accent'], 130) if hover else tint(state, 110) if row['status'] == 'waiting' else QColor(colors['border'])
            p.setPen(QPen(border, 1))
            p.setBrush(card)
            p.drawRoundedRect(rect.adjusted(.5, .5, -.5, -.5), 11, 11)
            draw_logo(p, QRectF(rect.left() + 9, rect.top() + 9, 28, 28), row['kind'], colors, self.font(),
                      colors['control'] if neon else "#ffffff")
            text(row['title_rect'], row['title'], "title", colors['text'])
            # Status pill; its lit dot is painted live by paint_dots.
            pill = row['pill_rect']
            p.setPen(QPen(tint(state, 130 if neon else 100), 1))
            p.setBrush(tint(state, 34 if neon else 26))
            p.drawRoundedRect(pill.adjusted(.5, .5, -.5, -.5), 9, 9)
            text(pill.adjusted(17, 0, -6, 0), row['pill'], "pill", mix(state, "#ffffff", .25) if neon else state, elide=False)
            # Current task, todo count and a thin progress line.
            current = row['current_rect']
            count = f"{row['done']}/{row['total']}" if row['total'] else ""
            count_width = m['small'].horizontalAdvance(count) + 6 if count else 0
            text(current.adjusted(0, 0, -count_width, 0), row['current'], "body",
                 colors['warning'] if row['status'] == 'waiting' and not row['current'].startswith('▸') else colors['text'])
            if count:
                text(current, count, "small", colors['muted'], Qt.AlignRight | Qt.AlignVCenter, elide=False)
                bar = row['bar_rect']
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(colors['track']))
                p.drawRoundedRect(bar, 1.5, 1.5)
                filled = QRectF(bar.left(), bar.top(), bar.width() * row['done'] / row['total'], bar.height())
                if filled.width() > 0:
                    if neon:
                        p.setBrush(tint(colors['glow'], 70))
                        p.drawRoundedRect(filled.adjusted(-1, -1.5, 1, 1.5), 2.5, 2.5)
                    p.setBrush(QColor(colors['accent']))
                    p.drawRoundedRect(filled, 1.5, 1.5)
            for chip, value, main in row['chips_placed']:
                if main:
                    p.setPen(QPen(tint(colors['accent'], 120 if neon else 90), 1))
                    p.setBrush(tint(colors['accent'], 30) if neon else QColor(colors['accent_soft']))
                    color = mix(colors['accent'], "#ffffff", .3) if neon else QColor(colors['accent'])
                else:
                    p.setPen(QPen(QColor(colors['border']), 1) if neon else Qt.NoPen)
                    p.setBrush(QColor(255, 255, 255, 10) if neon else QColor(colors['control']))
                    color = QColor(colors['muted'])
                p.drawRoundedRect(chip.adjusted(.5, .5, -.5, -.5), 6, 6)
                text(chip, value, "small", color, Qt.AlignCenter, elide=False)
            text(row['elapsed_rect'], row['elapsed'], "small", colors['muted'])
        if self.footer is not None:
            hover = self.hover == 'more'
            if hover:
                p.setPen(Qt.NoPen)
                p.setBrush(tint(colors['accent'], 26))
                p.drawRoundedRect(self.footer, 9, 9)
            font = QFont(self.fonts['body'])
            font.setUnderline(hover)
            p.setFont(font)
            p.setPen(QColor(colors['accent']))
            p.drawText(self.footer, Qt.AlignCenter, f"전체 작업 보기 · 외 {self.extra}개  ›")


class ComputerPet(CircleButton):
    """Pixel mascot with speech bubble and drag/click separation."""
    def __init__(self, owner):
        super().__init__(owner)
        self.setFixedSize(96, 96)
        from pixel_pet import Life
        self.animation_state = 0
        self.status_row = 3
        self.preview_row = None
        self.life = Life()  # row/frame/idle scheduler; tests seed self.life.rng
        self.setMouseTracking(True)  # hover eyes follow the cursor
        # Single shot, re-armed with each frame's own time: a still pose costs one wake-up every few seconds.
        self.idle = QTimer(self)
        self.idle.setSingleShot(True)
        self.idle.timeout.connect(self.tick)
        self.bubble_timer = QTimer(self)
        self.bubble_timer.setSingleShot(True)
        self.bubble_timer.setInterval(350)
        self.bubble_timer.timeout.connect(self.show_bubble)
        self.bubble = PetBubble(self)

    @property
    def frame(self):
        return self.life.frame

    @frame.setter
    def frame(self, value):
        self.life.frame = value

    def look_side(self, x):
        return -1 if x < 36 else 1 if x > 60 else 0

    def reduced(self):
        return self.owner.reduce_motion.isChecked() and self.preview_row is None

    def mode(self):
        """How the state row plays: once as a preview, looped while held, hover reactions, or 3 cycles then idle."""
        if self.preview_row is not None:
            return "preview"
        if self.dragging:
            return "held"
        if self.animation_state == 4:
            return "hover"
        if self.owner.agent_activity or self.owner.jobs or self.owner.calendar.job:
            return "held"
        return "status"

    def enterEvent(self, event):
        self.life.look = self.look_side(event.position().x())
        super().enterEvent(event)
        self.sync_animation()
        self.bubble_timer.start()

    def leaveEvent(self, event):
        self.bubble_timer.stop()
        super().leaveEvent(event)
        self.sync_animation()
        QTimer.singleShot(160, self.restore_activity)

    def restore_activity(self):
        if not self.underMouse() and not self.bubble.underMouse():
            self.show_activity()

    def show_activity(self):
        if not self.isVisible() or self.dragging or self.isDown() or self.underMouse():
            return
        if self.owner.agent_activity:
            if not self.bubble.underMouse():  # rows must not shift under a click; leaveEvent refreshes
                self.bubble.present(self, list(self.owner.agent_activity))
        else:
            self.bubble.hide()

    def show_bubble(self):
        if self.isVisible() and not self.dragging and not self.isDown():
            self.bubble.present(self)

    def mousePressEvent(self, event):
        self.preview_row = None
        self.bubble_timer.stop()
        self.bubble.hide()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        previous = animation_row(self)
        super().mouseMoveEvent(event)
        if self.dragging and animation_row(self) != previous:
            self.sync_animation()
        elif not self.dragging and not self.reduced() and self.life.look_at(self.look_side(event.position().x())):
            self.set_frame_interval()
            self.update()

    def mouseReleaseEvent(self, event):
        was_dragging = self.dragging
        super().mouseReleaseEvent(event)
        if was_dragging:
            self.sync_animation()
            self.show_activity()

    def sync_animation(self):
        self.animation_state = animation_row(self)
        self.life.restart(self.animation_state, self.mode(), self.reduced())
        self.set_frame_interval()
        self.update()

    def set_status(self, row):
        self.status_row = row
        if self.isVisible():
            self.sync_animation()

    def set_frame_interval(self):
        if self.reduced():
            self.idle.stop()
            return
        self.idle.setInterval(self.life.duration(jitter=self.preview_row is None))  # previews keep exact timing
        if self.isVisible():
            self.idle.start()

    def contextMenuEvent(self, event):
        from pixel_pet import PREVIEW_ROWS
        menu = QMenu(self)
        action = menu.addAction("빠른 일정 입력")
        animations = menu.addMenu("애니메이션 미리보기")
        previews = {animations.addAction(ANIMATION_NAMES[row]): row for row in PREVIEW_ROWS}
        show_models = menu.addAction("말풍선에 모델·추론강도 표시")
        show_models.setCheckable(True)
        show_models.setChecked(self.owner.settings.value("pet/show_models", True, type=bool))
        fade = menu.addMenu("말풍선 투명도")
        opacities = {}
        for value in (100, 90, 80, 70, 60, 50):
            choice = fade.addAction(f"{value}%" + (" · 불투명" if value == 100 else ""))
            choice.setCheckable(True)
            choice.setChecked(value == self.owner.bubble_opacity)
            opacities[choice] = value
        chosen = menu.exec(event.globalPos())
        if chosen in opacities:
            self.owner.set_bubble_opacity(opacities[chosen])
        elif chosen == show_models:
            self.owner.settings.setValue("pet/show_models", show_models.isChecked())
            self.show_activity()
        elif chosen == action:
            if self.owner.collapsed:
                self.owner.toggle_collapsed()
            self.owner.set_page("calendar")
            self.owner.calendar.quick_input.setFocus()
        elif chosen in previews:
            self.play_animation(previews[chosen])

    def play_animation(self, row):
        if row not in range(len(DURATIONS)):
            return
        self.preview_row = row
        self.animation_state = row
        self.life.play(row)
        self.set_frame_interval()
        self.update()

    def showEvent(self, event):
        super().showEvent(event)
        self.sync_animation()
        # Folding changes the parent size after this event; anchor to the final layout.
        QTimer.singleShot(0, self.show_activity)

    def hideEvent(self, event):
        self.idle.stop()
        self.preview_row = None
        self.life.play(0)  # come back standing, not mid-fidget
        self.bubble_timer.stop()
        self.bubble.hide()
        super().hideEvent(event)

    def tick(self):
        state = animation_row(self)
        if state != self.animation_state:
            self.sync_animation()
            return
        if self.reduced():
            self.frame = 0
        elif not self.life.advance(state, self.mode()):
            self.preview_row = None
            self.sync_animation()
            return
        self.set_frame_interval()
        self.update()

    def mood(self):
        now = datetime.now().astimezone()
        if self.owner.calendar.loaded_day == now.date():
            for item in self.owner.calendar.events:
                raw = item.get("start", {}).get("dateTime")
                if raw and 0 < (datetime.fromisoformat(raw.replace("Z", "+00:00")) - now).total_seconds() <= 600:
                    return "schedule"
        return "low" if any(self.owner.pet_low.values()) else "happy"

    def paintEvent(self, event):
        paint_computer(self)


class HomeButton(AppIconButton):
    def __init__(self, owner):
        super().__init__("home", owner)
        self.setFixedSize(40, 36)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.translate(20, 18)
        p.scale(self.scale, self.scale)
        p.setPen(QPen(QColor(self.colors["accent"] if self.hasFocus() or self.underMouse() else self.colors["border"]), 1))
        p.setBrush(QColor(self.colors["selected"] if self.isDown() else self.colors["control"]))
        p.drawRoundedRect(QRectF(-19, -17, 38, 34), 10, 10)
        self.icon().paint(p, -11, -11, 22, 22)


def activate_existing(socket_path, mode="compact"):
    # Reply "ok": the running widget is shown. "switch": it closes so this mode can start.
    client = QLocalSocket()
    client.connectToServer(str(socket_path))
    if not client.waitForConnected(1500):
        return ""
    client.write(mode.encode() + b"\n")
    client.flush()
    while not client.canReadLine() and client.waitForReadyRead(1500):
        pass
    reply = client.readLine().data().decode(errors="replace").strip()
    client.abort()
    return reply


def listen_for_activation(widget, socket_path, mode="compact"):
    # Called only by the process holding the instance lock; stale removal is safe.
    QLocalServer.removeServer(str(socket_path))
    server = QLocalServer(widget)
    server.setSocketOptions(QLocalServer.UserAccessOption)
    if not server.listen(str(socket_path)):
        raise RuntimeError("위젯 창 활성화 연결을 열지 못했습니다: " + server.errorString())

    def answer(client):
        if not client.canReadLine():
            return
        request = client.readLine().data().decode(errors="replace").strip()
        if not server.isListening():
            # Closing: no reply, so the new launch keeps waiting for the lock.
            client.abort()
            return
        switch = request in ("compact", "desktop") and request != mode
        client.write(b"switch\n" if switch else b"ok\n")
        client.flush()
        client.disconnectFromServer()
        if switch:
            QTimer.singleShot(0, widget.close)
        else:
            widget.bring_to_front()

    def activate():
        while server.hasPendingConnections():
            client = server.nextPendingConnection()
            client.disconnected.connect(client.deleteLater)
            client.readyRead.connect(lambda client=client: answer(client))
            answer(client)

    server.newConnection.connect(activate)
    widget.activation_server = server
    return server


class Fetch(QThread):
    result = Signal(str, object, str)

    def __init__(self, account, parent):
        super().__init__(parent)
        self.account = dict(account)
        self.key = account["id"]

    def run(self):
        try:
            self.result.emit(self.key, PROVIDERS[self.account["kind"]](self.account), "")
        except QuotaError as error:
            self.result.emit(self.key, None, str(error))
        except Exception:
            # CLI payloads and exceptions can contain credentials: never display them.
            self.result.emit(self.key, None, "응답 형식·연결 확인 필요")


class ResizeGrip(QSizeGrip):
    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        color = self.palette().color(QPalette.WindowText)
        color.setAlpha(130)
        painter.setPen(QPen(color, 2, Qt.SolidLine, Qt.RoundCap))
        painter.drawLine(5, 14, 14, 5)
        painter.drawLine(11, 14, 14, 11)


class Card(GlowFrame):
    billing_requested = Signal(str)
    remove_requested = Signal(str)
    relogin_requested = Signal(str)
    radius = 18

    def __init__(self, account):
        super().__init__()
        kind = account["kind"]
        _, subtitle, _, url = service_info(kind)
        title = account_title(account)
        self.key = account["id"]
        self.kind = kind
        self.setProperty("service", kind)
        self.setObjectName("card")
        self.setAttribute(Qt.WA_StyledBackground, True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(10)
        heading = QHBoxLayout()
        heading.setSpacing(12)
        if kind == "codex":
            badge = LogoButton(kind, 36)
            badge.setCursor(Qt.PointingHandCursor)
            badge.setAccessibleName("ChatGPT 프로그램 열기")
            badge.setToolTip("ChatGPT 열기")
            badge.clicked.connect(self.open_chatgpt)
        else:
            badge = LogoBadge(kind, 36)
            badge.setAccessibleName(title + " 로고")
        heading.addWidget(badge, 0, Qt.AlignTop)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        name_row = self.name_row = QHBoxLayout()
        name_row.setSpacing(8)
        name_row.addWidget(label(title, "serviceTitle"))
        self.plan_badge = PlanBadge()
        self.plan_badge.hide()
        name_row.addWidget(self.plan_badge, 0, Qt.AlignVCenter)
        name_row.addStretch(1)
        titles.addLayout(name_row)
        self.plan = label("플랜 확인 중", "caption")
        titles.addWidget(self.plan)
        heading.addLayout(titles, 1)
        link = QPushButton("↗")
        link.setObjectName("link")
        link.setFixedSize(28, 28)
        link.setAccessibleName(title + " 서비스 페이지 열기")
        link.setToolTip(title + " 서비스 페이지 열기")
        link.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(url)))
        heading.addWidget(link, 0, Qt.AlignTop)
        self.menu_button = QToolButton()
        self.menu_button.setObjectName("cardMenu")
        self.menu_button.setText("⋯")
        self.menu_button.setFixedSize(28, 28)
        self.menu_button.setAccessibleName(title + " 계정 메뉴")
        self.menu_button.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(self.menu_button)
        menu.addAction("다시 로그인").triggered.connect(lambda: self.relogin_requested.emit(self.key))
        menu.addAction("계정 제거…").triggered.connect(lambda: self.remove_requested.emit(self.key))
        self.menu_button.setMenu(menu)
        heading.addWidget(self.menu_button, 0, Qt.AlignTop)
        layout.addLayout(heading)
        summary = QHBoxLayout()
        summary.setSpacing(12)
        self.summary_label = label(subtitle, "secondary")
        summary.addWidget(self.summary_label, 1)
        self.amount = GlowLabel("—")
        self.amount.setObjectName("amount")
        self.amount.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        summary.addWidget(self.amount)
        layout.addLayout(summary)
        self.bar = NeonBar(6)
        layout.addWidget(self.bar)
        foot = QHBoxLayout()
        self.reset = label("로그인된 계정에서 조회 중", "caption")
        foot.addWidget(self.reset, 1)
        self.details_button = QPushButton("상세")
        self.details_button.setObjectName("detailsButton")
        self.details_button.setCheckable(True)
        self.details_button.setAccessibleName(title + " 기간별 한도 펼치기")
        foot.addWidget(self.details_button)
        layout.addLayout(foot)
        if kind not in PROVIDERS:
            self.amount.setText("—")
            for item in (self.summary_label, self.amount):
                item.hide()
            self.bar.hide()
            self.details_button.hide()
            self.reset.setText("이 에이전트는 사용량 한도를 제공하지 않습니다")
        self.details = QWidget()
        self.rows = QVBoxLayout(self.details)
        self.rows.setContentsMargins(0, 2, 0, 0)
        self.rows.setSpacing(10)
        self.details.hide()
        layout.addWidget(self.details)
        self.details_button.toggled.connect(self.toggle_details)
        self.status = label("", "status")
        self.status.hide()
        layout.addWidget(self.status)
        # A card stretched to its grid row keeps the footer at the bottom, level with its neighbor.
        layout.addStretch(1)
        divider = QFrame()
        divider.setObjectName("divider")
        divider.setFixedHeight(1)
        layout.addWidget(divider)
        # Footer: price and next payment side by side, then the nearest quota reset.
        facts = QGridLayout()
        facts.setHorizontalSpacing(16)
        facts.setVerticalSpacing(1)
        facts.addWidget(label("요금", "factKey"), 0, 0)
        facts.addWidget(label("다음 결제", "factKey"), 0, 1)
        self.price = label("요금 미확인", "factValue")
        facts.addWidget(self.price, 1, 0)
        self.billing = label("미설정", "factValue")
        facts.addWidget(self.billing, 1, 1)
        self.billing_button = QPushButton("설정")
        self.billing_button.setObjectName("factButton")
        self.billing_button.setAccessibleName(title + " 결제일 설정")
        self.billing_button.setToolTip("결제일·요금 설정")
        self.billing_button.clicked.connect(lambda: self.billing_requested.emit(self.key))
        facts.addWidget(self.billing_button, 0, 2, 2, 1, Qt.AlignRight | Qt.AlignVCenter)
        facts.setColumnStretch(0, 1)
        facts.setColumnStretch(1, 1)
        layout.addLayout(facts)
        self.next_reset = label("", "caption")
        self.next_reset.hide()
        layout.addWidget(self.next_reset)
        self.last_success = None
        self.data = []
        self.captions = []
        self.error = ""

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # A narrow card puts the plan pill under the name instead of squeezing both.
        self.name_row.setDirection(QBoxLayout.TopToBottom if self.width() < 340 else QBoxLayout.LeftToRight)

    def open_chatgpt(self):
        started, _ = QProcess.startDetached("chatgpt", [])
        if not started:
            QMessageBox.warning(self, "ChatGPT", "ChatGPT 프로그램을 실행하지 못했습니다. 설치 상태를 확인해주세요.")

    def toggle_details(self, expanded):
        self.details.setVisible(expanded)
        self.details_button.setText("접기" if expanded else "상세")

    def set_warning(self, warning):
        self.setProperty("warning", warning)
        for item in (self, self.status, self.bar):
            item.style().unpolish(item)
            item.style().polish(item)
        self.update()

    def update_result(self, rows, error):
        self.error = error or ""
        if error:
            if not self.last_success:
                self.reset.setText("아직 조회된 한도가 없습니다")
            previous = f" · 마지막 성공 {self.last_success}" if self.last_success else ""
            self.status.setText(error + previous)
            self.status.show()
            self.set_warning(True)
            self.setToolTip("표시된 값은 마지막 성공 당시 값입니다." if self.last_success else error)
            return
        def priority(row):
            weekly = "주간" in row["label"] or row["label"].startswith("이번 주")
            # The main weekly bucket of each service leads its card (agy: Gemini before Claude and GPT).
            overall = "전체 모델" in row["label"] or row["label"] in ("Codex · 주간", "Gemini · 주간")
            remaining = row["remaining"]
            return (not weekly, not (weekly and overall),
                    remaining if remaining is not None else float("inf"))

        rows = sorted(rows, key=priority)
        self.data = rows
        primary = rows[0]
        remaining = primary["remaining"]
        self.amount.setText("무제한" if remaining is None else f"{remaining:g}%")
        self.amount.setAccessibleName("남은 한도 " + self.amount.text())
        self.summary_label.setText(primary["label"] + "\n" + ("제한 없음" if remaining is None else "남은 한도"))
        self.bar.setVisible(remaining is not None)
        self.bar.setValue(round(remaining * 10) if remaining is not None else 1000)
        self.bar.setAccessibleName(primary["label"] + " 남은 한도")
        self.reset.setText(reset_line(primary) if remaining is not None else "사용량 제한 없음")
        for item in (self.amount, self.bar):
            set_risk(item, risk_level(remaining))
        self.set_warning(any(row["remaining"] is not None and row["remaining"] <= 20 for row in rows))
        while self.rows.count():
            self.rows.takeAt(0).widget().deleteLater()
        self.captions = []
        for row in rows:
            box = QWidget()
            stack = QVBoxLayout(box)
            stack.setContentsMargins(0, 0, 0, 0)
            stack.setSpacing(3)
            line = QHBoxLayout()
            line.addWidget(label(row["label"], "rowTitle"), 1)
            remaining = row["remaining"]
            amount = "무제한" if remaining is None else f"{remaining:g}% 남음"
            value = label(amount, "rowValue")
            value.setWordWrap(False)
            set_risk(value, risk_level(remaining))
            line.addWidget(value)
            stack.addLayout(line)
            if remaining is not None:
                bar = NeonBar(4)
                bar.setValue(round(remaining * 10))
                bar.setAccessibleName(row["label"] + " " + amount)
                set_risk(bar, risk_level(remaining))
                stack.addWidget(bar)
                caption = label(reset_line(row), "caption")
                self.captions.append((caption, row))
                stack.addWidget(caption)
            self.rows.addWidget(box)
        self.last_success = datetime.now().strftime("%m/%d %H:%M:%S")
        self.status.setText("갱신 " + self.last_success)
        self.status.hide()
        self.details.setToolTip("마지막 갱신 " + self.last_success)
        self.setToolTip("")
        self.show_next_reset()

    def show_next_reset(self, now=None):
        row = nearest_reset(self.data, now)
        self.next_reset.setVisible(row is not None)
        if row is not None:
            self.next_reset.setText(f"가장 가까운 초기화 · {row['label']} · {time_left(row['reset_at'], now)}")

    def refresh_countdown(self, now=None):
        if self.data and self.data[0]["remaining"] is not None:
            self.reset.setText(reset_line(self.data[0], now))
        for caption, row in self.captions:
            caption.setText(reset_line(row, now))
        self.show_next_reset(now)


class QuotaRow(GlowFrame):
    activated = Signal(str)
    radius = 14

    def __init__(self, account):
        super().__init__()
        self.key = account["id"]
        self.title = account_title(account)
        self.setProperty("service", account["kind"])
        self.setObjectName("quotaRow")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.PointingHandCursor)
        stack = QVBoxLayout(self)
        stack.setContentsMargins(12, 9, 12, 9)
        stack.setSpacing(4)
        line = QHBoxLayout()
        line.setSpacing(10)
        line.addWidget(LogoBadge(account["kind"], 28))
        line.addWidget(label(self.title, "serviceTitle"), 1)
        self.amount = GlowLabel("—")
        self.amount.setObjectName("quotaAmount")
        line.addWidget(self.amount)
        stack.addLayout(line)
        self.caption = label("", "caption")
        stack.addWidget(self.caption)
        self.bar = NeonBar(4)
        policy = self.bar.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.bar.setSizePolicy(policy)
        stack.addWidget(self.bar)

    def update_card(self, card):
        rows, remaining = card.data, None
        if rows:
            primary = rows[0]
            remaining = primary["remaining"]
            amount = "무제한" if remaining is None else f"{remaining:g}%"
            when = "제한 없음" if remaining is None else time_left(primary.get("reset_at")) or primary["reset"]
            caption = " · ".join(v for v in (primary["label"], when) if v)
            tip = [" · ".join(v for v in (f"{row['label']}: " + ("무제한" if row["remaining"] is None else f"{row['remaining']:g}% 남음"),
                                           reset_line(row)) if v) for row in rows]
        else:
            amount, caption, tip = ("조회 실패" if card.error else "—"), card.reset.text(), []
        self.amount.setText(amount)
        self.caption.setText(caption)
        self.bar.setVisible(remaining is not None)
        self.bar.setValue(round(remaining * 10) if remaining is not None else 0)
        for item in (self.amount, self.bar):
            # A failed lookup with nothing to show is flagged like a low quota.
            set_risk(item, "low" if card.error and not rows else risk_level(remaining))
        self.setToolTip("\n".join(([card.error] if card.error else []) + tip))
        self.setAccessibleName(f"{self.title} {amount} · 카드로 자세히 보기")

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self.activated.emit(self.key)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self.activated.emit(self.key)
        else:
            super().keyPressEvent(event)


class ActivityFetch(QThread):
    result = Signal(list)

    def run(self):
        try:
            activity = read_activity(detailed=True, extra_agents=True)
        except Exception as error:
            # Keep the last result on screen; the next poll tries again.
            print(f"agent activity scan failed: {type(error).__name__}: {error}", file=sys.stderr)
            return
        self.result.emit(activity)


class Widget(QWidget):
    def __init__(self, smoke=False):
        super().__init__()
        self.smoke = smoke
        # Logout or kill skips closeEvent; save the window shortly after it settles.
        self.geometry_timer = QTimer(self)
        self.geometry_timer.setSingleShot(True)
        self.geometry_timer.setInterval(1000)
        self.geometry_timer.timeout.connect(self.save_geometry)
        self.activation_server = None
        self.settings_prefix = getattr(self, "settings_prefix", "")
        self.settings = QSettings("wego", "ai-quota-widget")
        self.notifications = Notifications(self.settings, self.send_notification, persist=not smoke)
        self.jobs = []
        self.pet_low = {}
        self.pet_quotas = {}
        self.agent_activity = []
        self.activity_tracker = ActivityTracker()
        self.activity_job = None
        self.collapsed = False
        self.fold_transition = FoldTransition(self)
        # Last successful snapshot per account without its rows: plan, account, org, tier, renews.
        self.meta = {}
        self.accounts = load_accounts(self.settings)
        self.logins = []
        self.pending_deletes = {}
        if not smoke:
            cleanup_pending(self.accounts, self.settings)
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(QIcon.fromTheme("utilities-system-monitor"))
        self.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_QuitOnClose, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setMouseTracking(True)
        self.setObjectName("window")
        self.setMinimumSize(360, 440)
        area = QApplication.primaryScreen().availableGeometry()
        self.resize(430, min(780, area.height() - 40))
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 12)
        self.surface = QFrame()
        self.surface.setObjectName("surface")
        # Window shadow (blur, y offset, rgba), painted from a cached pixmap; no graphics effects, glows are painted too.
        self.shadow = (24, 4, (0, 0, 0, 65))
        outer.addWidget(self.surface)
        self.restore_button = ComputerPet(self)
        self.restore_button.setAccessibleName("Claude 마스코트 · 클릭하여 위젯 열기")
        self.restore_button.clicked.connect(self.toggle_collapsed)
        outer.addWidget(self.restore_button, 0, Qt.AlignCenter)
        self.restore_button.hide()
        layout = QVBoxLayout(self.surface)
        layout.setContentsMargins(18, 18, 18, 12)
        layout.setSpacing(12)
        title = QHBoxLayout()
        title.addStretch(1)
        menu_button = QToolButton()
        menu_button.setText("설정")
        menu_button.setAccessibleName("위젯 설정")
        menu_button.setPopupMode(QToolButton.InstantPopup)
        self.menu = QMenu(menu_button)
        self.auto = self.menu.addAction("로그인 시 자동 시작")
        self.auto.setCheckable(True)
        self.auto.setChecked(self.autostart_enabled())
        self.auto.toggled.connect(self.set_autostart)
        self.reduce_motion = self.menu.addAction("동작 줄이기")
        self.reduce_motion.setCheckable(True)
        self.reduce_motion.setChecked(self.settings.value("reduce_motion", False, type=bool))
        self.reduce_motion.toggled.connect(self.set_reduced_motion)
        alerts = self.menu.addMenu("알림")
        calendar_alerts = alerts.addMenu("일정 시작 알림")
        self.reminder_actions = []
        for minutes, text in ((0, "끄기"), (5, "5분 전"), (10, "10분 전")):
            action = calendar_alerts.addAction(text)
            action.setCheckable(True)
            action.setChecked(self.settings.value("notify/calendar", 10, type=int) == minutes)
            action.triggered.connect(lambda checked=False, m=minutes: self.set_reminder(m))
            self.reminder_actions.append((minutes, action))
        self.alerts = alerts
        self.quota_alert_menus = []
        self.waiting_action = alerts.addAction("에이전트 승인 대기")
        self.waiting_action.setCheckable(True)
        self.waiting_action.setChecked(self.settings.value("notify/agents/waiting", True, type=bool))
        self.waiting_action.toggled.connect(lambda enabled: self.settings.setValue("notify/agents/waiting", enabled))
        self.done_action = alerts.addAction("에이전트 작업 완료·실패 알림")
        self.done_action.setCheckable(True)
        self.done_action.setChecked(self.settings.value("notify/agents/done", True, type=bool))
        self.done_action.toggled.connect(lambda enabled: self.settings.setValue("notify/agents/done", enabled))
        self.menu.addSeparator()
        opacity_panel = QWidget()
        opacity_panel.setMinimumWidth(230)
        opacity_layout = QVBoxLayout(opacity_panel)
        opacity_layout.setContentsMargins(14, 8, 14, 10)
        self.opacity_text = label("투명도 0% · 선명하게")
        opacity_layout.addWidget(self.opacity_text)
        self.opacity_slider = QSlider(Qt.Horizontal)
        self.opacity_slider.setRange(0, 70)
        self.opacity_slider.setSingleStep(5)
        self.opacity_slider.setAccessibleName("위젯 투명도")
        self.opacity_slider.setToolTip("0%는 불투명, 70%는 가장 투명하게 표시")
        opacity_layout.addWidget(self.opacity_slider)
        opacity_action = QWidgetAction(self.menu)
        opacity_action.setDefaultWidget(opacity_panel)
        self.menu.addAction(opacity_action)
        self.opacity_slider.valueChanged.connect(self.set_transparency)
        try:
            transparency = int(self.settings.value("transparency", 0))
        except (TypeError, ValueError):
            transparency = 0
        self.set_transparency(transparency)
        self.bubble_opacity_text = label("")
        opacity_layout.addWidget(self.bubble_opacity_text)
        self.bubble_opacity_slider = QSlider(Qt.Horizontal)
        self.bubble_opacity_slider.setRange(30, 100)
        self.bubble_opacity_slider.setSingleStep(5)
        self.bubble_opacity_slider.setAccessibleName("말풍선 투명도")
        self.bubble_opacity_slider.setToolTip("펫 말풍선 배경: 100%는 불투명, 30%는 가장 투명 (글자는 그대로)")
        opacity_layout.addWidget(self.bubble_opacity_slider)
        self.bubble_opacity_slider.valueChanged.connect(self.set_bubble_opacity)
        self.set_bubble_opacity(self.settings.value("pet/bubble_opacity", 100))
        self.menu.addSeparator()
        plan_action = self.menu.addAction("Antigravity 플랜 직접 설정…")
        plan_action.triggered.connect(self.edit_antigravity_plan)
        sizes = self.menu.addMenu("위젯 크기")
        for name, width, height in (("작게", 360, 580), ("기본", 430, 780), ("크게", 520, 900)):
            action = sizes.addAction(name)
            action.triggered.connect(lambda checked=False, size=QSize(width, height): self.set_feature_size(size))
        menu_button.setMenu(self.menu)
        self.collapse_button = CircleButton(self, compact=True)
        self.collapse_button.setAccessibleName("마스코트로 접기")
        self.collapse_button.setToolTip("마스코트로 접기 · 항상 위에 표시")
        self.collapse_button.clicked.connect(self.toggle_collapsed)
        title.addWidget(self.collapse_button)
        title.addWidget(menu_button)
        close = QPushButton("×")
        close.setFixedSize(28, 28)
        close.setAccessibleName("위젯 닫기")
        close.setToolTip("닫기")
        close.clicked.connect(self.close)
        title.addWidget(close)
        layout.addLayout(title)
        appearance = QHBoxLayout()
        self.clock = label("", "clock")
        self.clock.setWordWrap(False)
        self.clock.setAccessibleName("현재 날짜와 시간")
        self.clock.setToolTip("PC 현지 시간")
        appearance.addWidget(self.clock, 1)
        self.update_clock()
        segment = QFrame()
        segment.setObjectName("segment")
        segment_layout = QHBoxLayout(segment)
        segment_layout.setContentsMargins(3, 3, 3, 3)
        segment_layout.setSpacing(2)
        self.theme_group = QButtonGroup(self)
        self.theme_buttons = {}
        for key, text in (("light", "라이트"), ("dark", "네온")):
            button = QPushButton(text)
            button.setObjectName("themeButton")
            button.setCheckable(True)
            button.setAccessibleName(text + " 모드")
            button.clicked.connect(lambda checked=False, mode=key: self.set_theme(mode))
            self.theme_group.addButton(button)
            self.theme_buttons[key] = button
            segment_layout.addWidget(button)
        title.insertWidget(0, segment)
        layout.addLayout(appearance)
        self.page_heading = NeonSign("", 28)
        layout.addWidget(self.page_heading)
        self.pages = QStackedWidget()
        self.page_opacity = PageFade(self.pages)
        self.page_motion = QVariantAnimation(self)
        self.page_motion.valueChanged.connect(self.page_opacity.setOpacity)
        self.page_motion.setDuration(160)
        self.page_motion.setEasingCurve(motion_curve())
        self.quota_page = QWidget()
        quota_layout = QVBoxLayout(self.quota_page)
        quota_layout.setContentsMargins(0, 0, 0, 0)
        quota_layout.setSpacing(12)
        self.quota_view_switch = QFrame()
        self.quota_view_switch.setObjectName("segment")
        switch_layout = QHBoxLayout(self.quota_view_switch)
        switch_layout.setContentsMargins(3, 3, 3, 3)
        switch_layout.setSpacing(2)
        self.quota_view_group = QButtonGroup(self)
        self.quota_view_buttons = {}
        for view, text in (("cards", "카드"), ("list", "목록")):
            button = QPushButton(text)
            button.setObjectName("themeButton")
            button.setCheckable(True)
            button.setAccessibleName(text + " 보기")
            button.clicked.connect(lambda checked=False, v=view: self.set_quota_view(v))
            self.quota_view_group.addButton(button)
            self.quota_view_buttons[view] = button
            switch_layout.addWidget(button)
        quota_header = QHBoxLayout()
        quota_header.addWidget(self.quota_view_switch)
        quota_header.addStretch(1)
        self.add_button = QPushButton("+ 추가")
        self.add_button.setAccessibleName("에이전트 추가")
        self.add_button.setToolTip("AI 에이전트 계정 추가")
        self.add_button.clicked.connect(self.add_account)
        quota_header.addWidget(self.add_button)
        quota_layout.addLayout(quota_header)
        self.empty_state = QFrame()
        self.empty_state.setObjectName("card")
        self.empty_state.setAttribute(Qt.WA_StyledBackground, True)
        empty_layout = QVBoxLayout(self.empty_state)
        empty_layout.setContentsMargins(18, 16, 18, 16)
        empty_layout.addWidget(label("등록된 에이전트가 없습니다.\n사용 중인 AI 에이전트 계정을 추가하면 남은 한도를 표시합니다.", "secondary"))
        quota_layout.addWidget(self.empty_state)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.viewport().setAutoFillBackground(False)
        content = QWidget()
        content.setObjectName("content")
        self.card_layout = QVBoxLayout(content)
        self.card_layout.setContentsMargins(0, 0, 2, 0)
        self.card_layout.setSpacing(12)
        self.add_tile = AddTile()
        self.add_tile.clicked.connect(self.add_account)
        self.card_layout.addWidget(self.add_tile)
        self.card_layout.addStretch()
        self.calendar = CalendarPanel(self)
        self.calendar.activity.connect(self.restore_button.set_status)
        self.scroll.setWidget(content)
        quota_layout.addWidget(self.scroll, 1)
        self.quota_list = QWidget()
        self.list_layout = QVBoxLayout(self.quota_list)
        self.list_layout.setContentsMargins(0, 0, 2, 0)
        self.list_layout.setSpacing(8)
        self.list_layout.addStretch()
        quota_layout.addWidget(self.quota_list, 1)
        self.cards, self.quota_rows = {}, {}
        self.sync_accounts()
        footer = QHBoxLayout()
        self.refresh_button = QPushButton("새로고침")
        self.refresh_button.clicked.connect(self.refresh)
        footer.addWidget(self.refresh_button)
        self.updated = label("3분마다 자동 갱신", "caption")
        self.updated.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        footer.addWidget(self.updated, 1)
        quota_layout.addLayout(footer)
        self.pages.addWidget(self.quota_page)
        self.calendar_scroll = QScrollArea()
        self.calendar_scroll.setWidgetResizable(True)
        self.calendar_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.calendar_scroll.viewport().setAutoFillBackground(False)
        calendar_content = QWidget()
        calendar_layout = QVBoxLayout(calendar_content)
        calendar_layout.setContentsMargins(0, 0, 2, 0)
        calendar_layout.addWidget(self.calendar)
        calendar_layout.addStretch()
        self.calendar_scroll.setWidget(calendar_content)
        self.pages.addWidget(self.calendar_scroll)
        layout.addWidget(self.pages, 1)
        self.dock = QFrame()
        self.dock.setObjectName("navigationDock")
        dock_layout = QGridLayout(self.dock)
        dock_layout.setContentsMargins(12, 14, 12, 12)
        dock_layout.setHorizontalSpacing(24)
        dock_layout.setVerticalSpacing(20)
        dock_layout.setColumnStretch(0, 1)
        dock_layout.setColumnStretch(3, 1)
        self.page_buttons = {}
        self.page_group = QButtonGroup(self)
        apps = [("quota", "AI 한도"), ("calendar", "캘린더"), ("todo", "할 일")]
        apps.extend((key, value[0]) for key, value in WEB_APPS.items())
        for index, (key, text) in enumerate(apps):
            button = AppIconButton(key, self)
            button.setObjectName("pageButton")
            button.setText(text)
            button.setCheckable(key not in WEB_APPS)
            button.setAccessibleName(text + (" 웹사이트 열기" if key in WEB_APPS else " 화면"))
            button.setToolTip(text + (" · 기본 브라우저에서 열기" if key in WEB_APPS else ""))
            if key in WEB_APPS:
                button.clicked.connect(lambda checked=False, app=key: self.open_web_app(app))
            else:
                button.clicked.connect(lambda checked=False, page=key, source=button: self.set_page(
                    page, animate=source.pointer_activation))
                self.page_group.addButton(button)
            self.page_buttons[key] = button
            if index == len(apps) - 1 and len(apps) % 2:
                dock_layout.addWidget(button, index // 2, 1, 1, 2, Qt.AlignCenter)
            else:
                dock_layout.addWidget(button, index // 2, index % 2 + 1)
        self.home_page = QWidget()
        home_layout = QVBoxLayout(self.home_page)
        home_layout.setContentsMargins(0, 0, 0, 0)
        home_layout.setSpacing(0)
        home_layout.addStretch(1)
        self.home_sign = NeonSign(APP_NAME, 34, brand=True)
        home_layout.addWidget(self.home_sign, 0, Qt.AlignHCenter)
        home_layout.addWidget(self.dock)
        home_layout.addStretch(2)
        self.neon_signs = [self.home_sign, self.page_heading]
        # One-time "turn-on" flicker when the window first opens; skipped with reduced motion.
        self.neon_motion = QVariantAnimation(self)
        self.neon_motion.setDuration(900)
        for step, value in ((0, 0.0), (.1, .85), (.16, .15), (.3, 1.0), (.36, .4), (.5, 1.0), (1, 1.0)):
            self.neon_motion.setKeyValueAt(step, value)
        self.neon_motion.valueChanged.connect(lambda value: [sign.set_lit(value) for sign in self.neon_signs])
        self.pages.addWidget(self.home_page)
        self.todo_scroll = QScrollArea()
        self.todo_scroll.setWidgetResizable(True)
        self.todo_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.todo_scroll.viewport().setAutoFillBackground(False)
        self.todo = TodoPanel(self.settings)
        self.todo_scroll.setWidget(self.todo)
        self.pages.addWidget(self.todo_scroll)
        bottom = QHBoxLayout()
        self.note = label("", "caption")
        self.note.hide()
        bottom.addWidget(self.note, 1)
        bottom.addStretch(1)
        self.home_button = HomeButton(self)
        self.home_button.setFixedSize(40, 36)
        self.home_button.setIconSize(QSize(22, 22))
        self.home_button.setToolTip("앱 메뉴로 돌아가기")
        self.home_button.setAccessibleName("앱 아이콘 메뉴로 돌아가기")
        self.home_button.clicked.connect(lambda: self.set_page("home", animate=self.home_button.pointer_activation))
        bottom.addWidget(self.home_button)
        self.grip = ResizeGrip(self)
        self.grip.setFixedSize(18, 18)
        self.grip.setToolTip("드래그하여 위젯 크기 조절")
        self.grip.setAccessibleName("위젯 크기 조절")
        bottom.addWidget(self.grip)
        layout.addLayout(bottom)
        self.set_page("home")
        self.theme = self.settings.value("theme", "dark")
        self.set_theme(self.theme if isinstance(self.theme, str) and self.theme in THEMES else "dark")
        self.set_quota_view(self.settings.value("quota_view", "cards"), persist=False)
        geometry = None if smoke else self.settings.value(self.settings_prefix + "geometry")
        if isinstance(geometry, (QByteArray, bytes)) and geometry:
            self.restoreGeometry(geometry)
        else:
            area = QApplication.primaryScreen().availableGeometry()
            self.move(area.right() - self.width() - 20, area.top() + 30)
        if not any(screen.availableGeometry().intersects(self.frameGeometry()) for screen in QApplication.screens()):
            self.move(QApplication.primaryScreen().availableGeometry().topLeft())
        self.feature_size = self.settings.value(self.settings_prefix + "feature_size", self.size())
        if not isinstance(self.feature_size, QSize):
            self.feature_size = QSize(430, 780)
        self.resize(self.width(), 440)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(180_000)
        self.clock_timer = QTimer(self)
        self.clock_timer.timeout.connect(self.update_clock)
        self.clock_timer.start(1000)
        self.activity_timer = QTimer(self)
        self.activity_timer.setInterval(5000)
        self.activity_timer.timeout.connect(self.refresh_activity)
        if not smoke:
            self.activity_timer.start()
            QTimer.singleShot(0, self.refresh_activity)
        QTimer.singleShot(0, self.refresh)
        if not smoke:
            QTimer.singleShot(0, self.calendar.refresh)

    def showEvent(self, event):
        super().showEvent(event)
        if not getattr(self, "neon_started", False):
            self.neon_started = True
            if not self.smoke and not self.reduce_motion.isChecked() and THEMES[self.theme]["glow"]:
                self.neon_motion.start()

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.shadow is None or not self.surface.isVisible():
            return
        paint_surface_shadow(QPainter(self), self.surface.geometry(), *self.shadow)

    def refresh_activity(self):
        if self.activity_job is not None:
            return
        self.activity_job = ActivityFetch(self)
        self.activity_job.result.connect(self.received_activity)
        self.activity_job.finished.connect(self.finished_activity)
        self.activity_job.start()

    def received_activity(self, activity):
        self.agent_activity, notices = self.activity_tracker.update(activity)
        for item in notices:
            if item['status'] == 'waiting':
                if self.settings.value("notify/agents/waiting", True, type=bool):
                    self.send_notification(service_info(item['agent'])[0] + ' · 승인·입력 대기', item['label'])
                continue
            if self.settings.value("notify/agents/done", True, type=bool):
                self.send_notification(service_info(item['agent'])[0] + (' · 작업 실패' if item['status'] == 'failed' else ' · 작업 완료'), item['label'])
            self.restore_button.set_status(5 if item['status'] == 'failed' else 8)
        if self.restore_button.isVisible():
            if animation_row(self.restore_button) != self.restore_button.animation_state:
                self.restore_button.sync_animation()
            self.restore_button.update()
        self.restore_button.show_activity()

    def menu_pos(self):
        bubble = self.restore_button.bubble
        return bubble.pos() if bubble.isVisible() else QCursor.pos()

    def open_activity(self, task_id=None):
        """Focus the window of the session with this id, looked up now since the list may have changed;
        None asks which session first."""
        tasks = list(self.agent_activity)
        if task_id is None:
            menu = QMenu(self)
            choices = {menu.addAction(service_info(t['agent'])[0] + ' · ' + t['label']): t for t in tasks}
            task = choices.get(menu.exec(self.menu_pos()))
        else:
            task = next((t for t in tasks if t.get('id') == task_id), None)
        if task is None:
            return
        windows = None
        try:
            windows = XWindows()
            candidates = windows.candidates(task['agent'], task['target'])
            if not candidates:
                raise OSError('연결된 작업 창을 찾지 못했습니다. 해당 터미널이나 앱을 직접 열어주세요.')
            if len(candidates) == 1:
                chosen = candidates[0][0]
            else:
                menu = QMenu(self)
                choices = {menu.addAction(title): wid for wid, title in candidates}
                action = menu.exec(self.menu_pos())
                if action not in choices:
                    return
                chosen = choices[action]
            windows.activate(chosen)
        except OSError as error:
            QMessageBox.information(self, '작업 창 이동', str(error))
        finally:
            if windows is not None:
                windows.close()

    def finished_activity(self):
        self.activity_job.deleteLater()
        self.activity_job = None

    def update_clock(self):
        now = datetime.now().astimezone()
        quiet = self.collapsed or self.isMinimized()
        if not quiet:
            self.clock.setText(now.strftime("%Y.%m.%d %H:%M:%S"))
        if hasattr(self, "clock_timer"):
            interval = 60_000 if quiet else 1_000
            if self.clock_timer.interval() != interval:
                self.clock_timer.setInterval(interval)
        if hasattr(self, "page_buttons") and getattr(self, "clock_day", None) != now.date():
            self.page_buttons["calendar"].update()
            self.clock_day = now.date()
        if hasattr(self, "cards") and getattr(self, "billing_day", None) != now.date():
            self.update_billing()
        minute = now.replace(second=0, microsecond=0)
        if hasattr(self, "cards") and getattr(self, "clock_minute", None) != minute:
            self.clock_minute = minute
            self.update_countdowns()
        if quiet and self.reduce_motion.isChecked():
            self.restore_button.update()

    def update_countdowns(self):
        for card in self.cards.values():
            card.refresh_countdown()
        self.update_quota_list()

    def update_quota_list(self):
        for key, row in self.quota_rows.items():
            row.update_card(self.cards[key])

    def sync_accounts(self):
        """Create or drop cards so they match the registered accounts, in order."""
        ids = [account["id"] for account in self.accounts]
        for key in [key for key in self.cards if key not in ids]:
            for item in (self.cards.pop(key), self.quota_rows.pop(key)):
                item.setParent(None)
                item.deleteLater()
            for store in (self.meta, self.pet_quotas, self.pet_low):
                store.pop(key, None)
        for account in self.accounts:
            key = account["id"]
            if key in self.cards:
                continue
            card = Card(account)
            card.billing_requested.connect(self.edit_billing)
            card.remove_requested.connect(self.remove_account)
            card.relogin_requested.connect(self.relogin_account)
            row = QuotaRow(account)
            row.activated.connect(self.show_card)
            self.cards[key], self.quota_rows[key] = card, row
            if account["kind"] not in PROVIDERS:
                self.pet_quotas[key] = "한도 정보 없음"
            self.show_plan(key)
        self.layout_cards()
        self.empty_state.setVisible(not self.accounts)
        self.rebuild_alert_menus()
        self.update_billing()
        self.update_quota_list()

    def layout_cards(self):
        self.insert_missing(self.card_layout, self.cards, 2)
        self.insert_missing(self.list_layout, self.quota_rows)

    @staticmethod
    def insert_missing(layout, items, tail=1):
        # New accounts are appended, so only new widgets need inserting before the trailing items.
        for item in items.values():
            if layout.indexOf(item) < 0:
                layout.insertWidget(layout.count() - tail, item)

    def rebuild_alert_menus(self):
        for menu in self.quota_alert_menus:
            self.alerts.removeAction(menu.menuAction())
            menu.deleteLater()
        self.quota_alert_menus = []
        for account in self.accounts:
            if account["kind"] not in PROVIDERS:
                continue
            group = QMenu(account_title(account), self.alerts)
            for threshold in (20, 10):
                action = group.addAction(f"잔여 {threshold}% 이하")
                action.setCheckable(True)
                setting = f"notify/{account['id']}/{threshold}"
                action.setChecked(self.settings.value(setting, True, type=bool))
                action.toggled.connect(lambda enabled, name=setting: self.settings.setValue(name, enabled))
            self.alerts.insertMenu(self.waiting_action, group)
            self.quota_alert_menus.append(group)

    def account(self, key):
        return next((account for account in self.accounts if account["id"] == key), None)

    def new_label(self, kind):
        # A second account of the same agent needs a distinguishable title: the smallest unused number.
        titles, base = {account_title(account) for account in self.accounts}, service_info(kind)[0]
        if base not in titles:
            return ""
        number = 2
        while f"{base} {number}" in titles:
            number += 1
        return f"{base} {number}"

    def add_account(self):
        dialog = AddAccountDialog(self, self.accounts)
        choice = dialog.choice if dialog.exec() == AddAccountDialog.Accepted else None
        dialog.deleteLater()
        if not choice:
            return
        action, value = choice
        if action == "link":
            self.account_added(link_account(self.settings, self.accounts, value, self.new_label(value["kind"])))
            return
        self.start_login(Login(value, self), self.login_finished,
                         "터미널의 agy에서 /login을 마치면 카드가 갱신됩니다 · 최대 10분 대기"
                         if KINDS[value].get("switch") else "터미널에서 로그인을 마치면 카드가 추가됩니다 · 최대 10분 대기")

    def relogin_account(self, key):
        account = self.account(key)
        if account is None:
            return
        # Same id and profile: settings stay, and a cancelled re-login keeps the profile.
        self.start_login(Login(account["kind"], self, account), self.relogin_finished,
                         "터미널에서 로그인을 마치면 카드가 갱신됩니다 · 최대 10분 대기")

    def start_login(self, login, done, note):
        try:
            login.start()
        except (OSError, QuotaError) as error:
            login.deleteLater()
            # QuotaError names what is missing: the agent CLI or a terminal program.
            QMessageBox.warning(self, "에이전트 로그인", "로그인 터미널을 열지 못했습니다.\n"
                                + (str(error) if isinstance(error, QuotaError) else "터미널 실행 실패 · 터미널 프로그램 확인"))
            return
        login.finished.connect(lambda account, job=login: done(job, account))
        self.logins.append(login)
        self.note.setText(note)
        self.note.show()

    def relogin_finished(self, login, result):
        self.logins.remove(login)
        login.deleteLater()
        account = self.account(result["id"]) if result else None
        if account is None:
            self.note.setText("로그인이 확인되지 않았습니다 · 카드 메뉴에서 다시 시도해 주세요")
            return
        self.note.hide()
        self.fetch_account(account)
        self.show_card(account["id"])

    def login_finished(self, login, account):
        self.logins.remove(login)
        login.deleteLater()
        if account is None:
            self.note.setText("로그인이 확인되지 않아 계정을 추가하지 않았습니다")
            return
        existing = next((a for a in self.accounts if account["use_default"] and a["use_default"]
                         and a["kind"] == account["kind"]), None)
        if existing is not None:
            # A PC-wide login (agy) was switched: refresh the card instead of adding a duplicate.
            self.note.hide()
            self.account_added(existing)
            return
        account["label"] = self.new_label(account["kind"])
        self.accounts.append(account)
        save_accounts(self.settings, self.accounts)
        self.note.hide()
        self.account_added(account)

    def account_added(self, account):
        self.sync_accounts()
        self.fetch_account(account)
        self.show_card(account["id"])

    def remove_account(self, key):
        account = self.account(key)
        if account is None:
            return
        confirmed, delete_profile = confirm_remove(self, account_title(account), account)
        if not confirmed:
            return
        # A running fetch's CLI could write the folder back: delete it once that fetch ends.
        later = delete_profile and any(job.key == key for job in self.jobs)
        if later:
            self.pending_deletes[key] = account["profile_dir"]
        try:
            unregister(self.settings, self.accounts, key, delete_profile and not later)
        except OSError:
            self.profile_delete_failed(account["profile_dir"])
        self.sync_accounts()

    def profile_delete_failed(self, path):
        QMessageBox.warning(self, "계정 제거", "계정은 목록에서 제거했지만 프로필 폴더를 삭제하지 못했습니다.\n" + path)

    def set_quota_view(self, view, persist=True):
        view = view if view in ("cards", "list") else "cards"
        self.scroll.setVisible(view == "cards")
        self.quota_list.setVisible(view == "list")
        self.quota_view_buttons[view].setChecked(True)
        if persist and not self.smoke:
            self.settings.setValue("quota_view", view)

    def show_card(self, key):
        self.set_quota_view("cards")
        card = self.cards[key]
        # The cards were laid out while hidden; scroll once the page has been re-laid out.
        # Bound to the card: the call is dropped if the card or window is deleted first.
        QTimer.singleShot(0, card, lambda: self.scroll.ensureWidgetVisible(card, 0, 12))

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange and hasattr(self, "clock"):
            self.update_clock()

    def send_notification(self, title, body):
        if self.smoke:
            return False
        if WINDOWS:
            # No notify-send on Windows; a tray icon shows a native toast (plain text, no markup).
            if not QSystemTrayIcon.isSystemTrayAvailable():
                return False
            if getattr(self, "tray", None) is None:
                icon = self.windowIcon()
                self.tray = QSystemTrayIcon(icon if not icon.isNull() else QIcon(self.restore_button.grab()), self)
                self.tray.setToolTip(APP_NAME)
                self.tray.activated.connect(lambda _reason: self.bring_to_front())
                self.tray.show()
            self.tray.showMessage(title, body, QSystemTrayIcon.Information, 10_000)
            return True
        # Desktop notifications interpret markup; calendar titles are untrusted text.
        started, _ = QProcess.startDetached("notify-send", ["--app-name=check AI", "--icon=utilities-system-monitor",
                                                            "--", escape(title), escape(body)])
        if not started:
            self.note.setText("알림 전송 실패 · notify-send 설치 확인")
            self.note.show()
        return started

    def pet_summary(self):
        colors = THEMES[self.theme]
        now = datetime.now().astimezone()
        lines = []
        if self.calendar.loaded_day != now.date():
            lines.append("일정: 연결 또는 갱신 필요")
        else:
            upcoming = []
            for event in self.calendar.events:
                raw = event.get("start", {}).get("dateTime")
                if raw:
                    start = datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone()
                    if start >= now:
                        upcoming.append((start, str(event.get("summary") or "제목 없음")))
            if upcoming:
                start, title = min(upcoming)
                lines.append(f"다음 일정 · {start:%m/%d %H:%M}\n{title[:80]}")
            else:
                lines.append("조회된 다음 시간 지정 일정 없음")
        schedule = "<br>".join(escape(line).replace("\n", "<br>") for line in lines)
        rows = []
        for account in self.accounts:
            value = self.pet_quotas.get(account["id"], "조회 전")
            color = colors["warning"] if value == "조회 실패" else colors["text"]
            rows.append(f'<tr><td>{escape(account_title(account))}</td>'
                        f'<td align="right" style="color:{color};"><b>{escape(value)}</b></td></tr>')
        if not rows:
            rows.append('<tr><td>등록된 에이전트 없음</td></tr>')
        return (f'<qt><span style="color:{colors["accent"]}; font-size:11px;">MY DESK</span>'
                '<br><span style="font-size:16px;"><b>오늘 한눈에</b></span>'
                f'<p><span style="color:{colors["accent"]};">다가오는 일정</span><br>' + schedule + '</p>'
                f'<p><span style="color:{colors["accent"]};">AI 남은 한도</span></p>'
                '<table width="100%" cellspacing="0" cellpadding="4">' + ''.join(rows) + '</table>'
                f'<p style="color:{colors["muted"]}; font-size:10px;">클릭: 열기 · 드래그: 이동<br>우클릭: 빠른 일정 입력</p></qt>')

    def set_reminder(self, minutes):
        self.settings.setValue("notify/calendar", minutes)
        for value, action in self.reminder_actions:
            action.setChecked(value == minutes)

    def set_reduced_motion(self, enabled):
        self.restore_button.sync_animation()
        self.restore_button.bubble.sync_pulse()
        if not self.smoke:
            self.settings.setValue("reduce_motion", enabled)
        if enabled:
            self.neon_motion.stop()
            for sign in self.neon_signs:
                sign.set_lit(1.0)
            self.fold_transition.finish()
            self.setWindowOpacity(1 if self.collapsed else 1 - self.opacity_slider.value() / 100)
            self.page_motion.stop()
            self.page_opacity.setOpacity(1.0)
            for button in (*self.page_buttons.values(), self.collapse_button, self.restore_button, self.home_button):
                button.motion.stop()
                button.set_scale(1.0)

    def open_web_app(self, app):
        name, url = WEB_APPS[app]
        if not QDesktopServices.openUrl(QUrl(url)):
            QMessageBox.warning(self, name, "브라우저를 열지 못했습니다. 기본 브라우저 설정을 확인해주세요.")

    def set_page(self, page, animate=False):
        index = {"quota": 0, "calendar": 1, "home": 2, "todo": 3}[page]
        changed = self.pages.currentIndex() != index
        if changed and hasattr(self, "feature_size"):
            if page == "home":
                self.feature_size = self.size()
                self.settings.setValue(self.settings_prefix + "feature_size", self.feature_size)
                self.resize(self.width(), 440)
            elif self.pages.currentIndex() == 2:
                self.restore_feature_size()
        if changed and animate and not self.reduce_motion.isChecked():
            self.page_opacity.snapshot = self.pages.grab()
            self.page_opacity.setGeometry(self.pages.rect())
        self.pages.setCurrentIndex(index)
        if changed:
            self.page_motion.stop()
            if animate and not self.reduce_motion.isChecked():
                self.page_opacity.raise_()
                self.page_motion.setStartValue(0.0)
                self.page_motion.setEndValue(1.0)
                self.page_motion.start()
            else:
                self.page_opacity.setOpacity(1.0)
        self.page_heading.setVisible(page != "home")
        self.home_button.setVisible(page != "home")
        if page == "home":
            selected = self.page_group.checkedButton() or self.page_buttons["quota"]
            selected.setFocus(Qt.OtherFocusReason)
        else:
            self.page_buttons[page].setChecked(True)
            self.page_heading.setText({"quota": "AI 한도", "calendar": "일정", "todo": "할 일"}[page])
            self.home_button.setFocus(Qt.OtherFocusReason)
        if hasattr(self, "theme"):
            self.update_page_icons()

    def restore_feature_size(self):
        area = self.screen().availableGeometry()
        self.resize(self.feature_size.width(), min(self.feature_size.height(), area.height() - 20))
        self.move(max(area.left(), min(self.x(), area.right() - self.width() + 1)),
                  max(area.top(), min(self.y(), area.bottom() - self.height() + 1)))

    def set_feature_size(self, size):
        # Size presets apply to the AI 한도·일정 pages; the home page stays 440 tall.
        self.feature_size = size
        if self.pages.currentIndex() == 2:
            self.settings.setValue(self.settings_prefix + "feature_size", size)
        else:
            self.restore_feature_size()

    def update_page_icons(self):
        colors = THEMES[self.theme]
        home = QPixmap(48, 48)
        home.fill(Qt.transparent)
        painter = QPainter(home)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(QColor(colors["text"]), 3, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        for line in ((6, 22, 24, 7), (24, 7, 42, 22), (11, 19, 11, 40),
                     (37, 19, 37, 40), (11, 40, 19, 40), (29, 40, 37, 40),
                     (19, 40, 19, 28), (19, 28, 29, 28), (29, 28, 29, 40)):
            painter.drawLine(*line)
        painter.end()
        self.home_button.setIcon(QIcon(home))
        self.home_button.colors = colors
        for page, button in self.page_buttons.items():
            button.colors = colors
            button.update()

    def set_theme(self, theme):
        self.theme = theme
        colors = THEMES[theme]
        self.restore_button.bubble.invalidate()
        if self.restore_button.bubble.isVisible():
            if self.restore_button.underMouse():
                self.restore_button.bubble.present(self.restore_button)
            else:
                self.restore_button.show_activity()
        self.theme_buttons[theme].setChecked(True)
        if not self.smoke:
            self.settings.setValue("theme", theme)
        neon = bool(colors["glow"])
        if self.shadow is not None:
            # The window's one shadow becomes a faint orange bloom on the dark wall.
            self.shadow = (28, 0, (255, 106, 26, 38)) if neon else (24, 4, (0, 0, 0, 65))
            self.update()
        accent, soft = colors["accent"], colors["accent_soft"]
        primary = (f"background:{rgba(accent, .1)}; border:1px solid {accent}; color:{colors['core']}; font-weight:650;"
                   if neon else f"background:{accent}; border:1px solid {accent}; color:{colors['card']}; font-weight:700;")
        primary_hover = f"background:{rgba(accent, .22)};" if neon else f"background:{mix(accent, '#000000', .12).name()};"
        hover_border = rgba(accent, .65) if neon else colors["border"]
        self.setStyleSheet(f"""
            QWidget {{color:{colors['text']}; font-size:12px; background:transparent;}}
            QFrame#surface {{background:qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 {colors['background']},stop:1 {colors['sidebar'] if neon else colors['card']}); border:1px solid {colors['border']}; border-radius:32px;}}
            QWidget#card {{background:{colors['card']}; border:1px solid {colors['border']}; border-radius:18px;}}
            QFrame#navigationDock {{background:transparent; border:0;}}
            QLabel#clock {{font-family:{DISPLAY_CSS}; font-size:20px; font-weight:500; letter-spacing:.5px;}}
            QLabel#serviceTitle {{font-size:14px; font-weight:700;}}
            QLabel#secondary {{color:{colors['muted']}; font-size:11px;}}
            QLabel#caption, QLabel#status {{color:{colors['muted']}; font-size:11px;}}
            QFrame#divider {{background:{colors['border']}; border:0;}}
            QLabel#factKey {{color:{colors['muted']}; font-size:10px;}}
            QLabel#factValue {{font-size:12px; font-weight:650;}}
            QLabel#calendarListing {{font-size:13px; padding:12px 2px;}}
            QLabel#todoCount {{font-size:14px; font-weight:650; padding:8px 2px 2px 2px;}}
            QLabel#todoMessage {{color:{colors['warning']}; font-size:11px;}}
            QFrame#todoItem {{background:{colors['card']}; border:1px solid {colors['border']}; border-radius:14px;}}
            QLabel#todoText[completed='true'] {{color:{colors['muted']};}}
            QPushButton#todoAdd {{{primary}}}
            QPushButton#todoDelete {{background:transparent; border:0; color:{colors['muted']}; font-size:18px; padding:0;}}
            QWidget#eventCard {{background:{colors['background']}; border:1px solid {colors['border']}; border-radius:14px;}}
            QWidget#eventCard[current='true'] {{border:1px solid {accent};}}
            QLabel#eventTime {{color:{accent}; font-size:12px; font-weight:600;}}
            QLabel#success {{color:{colors['codex']}; padding:8px; font-weight:600;}}
            QComboBox {{background:{colors['control']}; border:1px solid {colors['border']}; border-radius:8px; padding:8px;}}
            QComboBox QAbstractItemView {{background:{colors['card']}; color:{colors['text']}; selection-background-color:{soft};}}
            QLabel#amount {{font-family:{DISPLAY_CSS}; font-size:26px; font-weight:600; color:{colors['core']};}}
            QLabel#quotaAmount {{font-family:{DISPLAY_CSS}; font-size:18px; font-weight:600; color:{colors['core']};}}
            QFrame#quotaRow {{background:{colors['card']}; border:1px solid {colors['border']}; border-radius:14px;}}
            QFrame#quotaRow:hover, QFrame#quotaRow:focus {{border-color:{accent};}}
            QLabel#rowTitle {{font-size:11px;}}
            QLabel#rowValue {{font-size:10px; font-weight:600;}}
            QPushButton, QToolButton {{border:1px solid {colors['border'] if neon else 'transparent'}; border-radius:10px; padding:5px 10px; background:{colors['control']}; font-size:11px;}}
            QPushButton:hover, QToolButton:hover {{border-color:{hover_border};}}
            QPushButton:pressed, QToolButton:pressed {{background:{colors['selected']};}}
            QPushButton:focus, QToolButton:focus {{border-color:{accent};}}
            QPushButton:disabled {{color:{colors['muted']};}}
            QPushButton#primaryButton {{{primary} padding:8px 14px; font-size:12px;}}
            QPushButton#primaryButton:hover, QPushButton#todoAdd:hover, QPushButton#eventSubmit:hover, QPushButton#calendarAdd:hover {{{primary_hover}}}
            QPushButton#primaryButton:disabled {{background:{colors['control']}; border-color:{colors['border']}; color:{colors['muted']};}}
            QPushButton#link {{background:transparent; border:0; font-size:17px; padding:0; color:{colors['muted']};}}
            QPushButton#link:hover {{color:{accent};}}
            QToolButton#cardMenu {{background:transparent; border:0; padding:0; color:{colors['muted']}; font-size:15px;}}
            QToolButton#cardMenu:hover {{color:{accent};}}
            QToolButton#cardMenu::menu-indicator {{image:none; width:0;}}
            QPushButton#detailsButton {{background:transparent; border:0; color:{colors['muted']}; padding:2px 4px; font-size:10px;}}
            QPushButton#detailsButton:hover, QPushButton#detailsButton:checked {{color:{accent};}}
            QPushButton#factButton {{background:transparent; border:1px solid {colors['border']}; border-radius:9px; color:{colors['muted']}; padding:3px 10px; font-size:11px;}}
            QPushButton#factButton:hover, QPushButton#factButton:focus {{border-color:{accent}; color:{accent};}}
            QFrame#segment {{background:{colors['control']}; border:1px solid {colors['border'] if neon else colors['control']}; border-radius:12px;}}
            QPushButton#themeButton {{background:transparent; border:0; padding:4px 10px; border-radius:9px;}}
            QPushButton#themeButton:checked {{background:{soft if neon else colors['selected']}; color:{accent if neon else colors['text']}; font-weight:650;}}
            QProgressBar {{background:{colors['track']}; border:0; border-radius:3px;}}
            QProgressBar::chunk {{border-radius:3px;}}
            QProgressBar#todoProgress::chunk {{background:{accent};}}
            QScrollArea {{border:0;}}
            QScrollBar:vertical {{width:4px; background:transparent; margin:0;}}
            QScrollBar::handle:vertical {{background:{colors['border']}; border-radius:2px; min-height:24px;}}
            QScrollBar::handle:vertical:hover {{background:{accent};}}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{height:0;}}
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{background:transparent;}}
            QMenu {{background:{colors['card']}; border:1px solid {colors['border']}; padding:6px;}}
            QDialog, QCalendarWidget {{background:{colors['card']};}}
            QLabel#eventHeading {{font-family:{DISPLAY_CSS}; font-size:22px; font-weight:600; color:{colors['core'] if neon else colors['text']};}}
            QListWidget#agentKinds {{background:{colors['background'] if neon else colors['control']}; border:1px solid {colors['border']}; border-radius:12px; padding:5px; outline:0;}}
            QListWidget#agentKinds::item {{padding:6px 8px; border-radius:8px; border:1px solid transparent;}}
            QListWidget#agentKinds::item:hover {{background:{colors['control'] if neon else colors['card']};}}
            QListWidget#agentKinds::item:selected {{background:{soft}; color:{colors['text']}; border:1px solid {rgba(accent, .55)};}}
            QListWidget#agentKinds::item:disabled {{color:{colors['muted']};}}
            QPushButton#keywordButton {{padding:7px 5px; border:1px solid {colors['border']}; border-radius:8px;}}
            QPushButton#keywordButton:checked {{background:{soft}; border-color:{accent}; color:{accent}; font-weight:600;}}
            QPushButton#eventSubmit {{{primary} font-size:13px;}}
            QPushButton#eventSubmit:disabled {{background:{colors['control']}; border-color:{colors['border']}; color:{colors['muted']};}}
            QPushButton#calendarAdd {{{primary}}}
            QPushButton#calendarAdd:disabled {{background:{colors['control']}; border-color:{colors['border']}; color:{colors['muted']};}}
            QCalendarWidget {{border:1px solid {colors['border']}; border-radius:12px; padding:8px;}}
            QCalendarWidget QWidget#qt_calendar_navigationbar {{background:{colors['control']}; border-radius:8px; padding:4px;}}
            QCalendarWidget QToolButton {{background:transparent; border:0; font-size:14px; font-weight:600; padding:7px; border-radius:6px;}}
            QCalendarWidget QToolButton:hover {{background:{colors['selected']};}}
            QCalendarWidget QAbstractItemView {{background:{colors['card']}; alternate-background-color:{colors['control']}; color:{colors['text']}; selection-background-color:{accent}; selection-color:{colors['card']}; font-size:14px; border:0; outline:0;}}
            QCalendarWidget QSpinBox {{background:{colors['control']}; color:{colors['text']}; font-size:14px; border:1px solid {colors['border']}; padding:4px;}}
            QLineEdit, QDateTimeEdit, QDateEdit {{background:{colors['control']}; border:1px solid {colors['border']}; border-radius:10px; padding:8px;}}
            QLineEdit:focus, QDateTimeEdit:focus, QDateEdit:focus {{border-color:{accent};}}
            QCheckBox::indicator {{width:14px; height:14px; border:1px solid {colors['muted']}; border-radius:3px; background:{colors['control']};}}
            QCheckBox::indicator:checked {{background:{accent}; border-color:{accent};}}
            QMenu::item {{padding:8px 20px; border-radius:6px;}}
            QMenu::item:selected {{background:{soft if neon else colors['control']};}}
            QSlider::groove:horizontal {{height:5px; background:{colors['track']}; border-radius:2px;}}
            QSlider::sub-page:horizontal {{background:{accent}; border-radius:2px;}}
            QSlider::handle:horizontal {{background:{colors['core'] if neon else colors['text']}; width:16px; margin:-6px 0; border-radius:8px;}}
            QSlider:focus {{border:1px solid {accent}; border-radius:4px;}}
            QToolTip {{background:{colors['card']}; color:{colors['text']}; border:1px solid {colors['border']}; padding:6px;}}
        """ + "\n".join(
            f"QWidget[service='{key}'] QLabel#rowValue {{color:{colors[key]};}} "
            f"QWidget[service='{key}'] QProgressBar::chunk {{background:{colors[key]};}}"
            for key in SERVICES
        ) + f"\nQWidget[warning='true'] QLabel#status {{color:{colors['warning']};}}" + "\n".join(
            # Per-service selectors are needed to outrank the service-colored chunk and rowValue rules.
            f"QProgressBar[risk='{risk}']::chunk, QWidget[service='{key}'] QProgressBar[risk='{risk}']::chunk {{background:{colors[token]};}} "
            f"QLabel[risk='{risk}'], QLabel#amount[risk='{risk}'], QLabel#quotaAmount[risk='{risk}'], "
            f"QWidget[service='{key}'] QLabel#rowValue[risk='{risk}'] {{color:{colors[token]};}}"
            for risk, token in (("low", "warning"), ("critical", "danger")) for key in SERVICES
        ))
        self.update_page_icons()

    def set_transparency(self, value):
        self.fold_transition.finish()
        value = max(0, min(70, int(value)))
        self.opacity_slider.blockSignals(True)
        self.opacity_slider.setValue(value)
        self.opacity_slider.blockSignals(False)
        self.opacity_text.setText(f"투명도 {value}%" + (" · 선명하게" if value == 0 else ""))
        self.setWindowOpacity(1 - value / 100)
        if not self.smoke:
            self.settings.setValue("transparency", value)

    def set_bubble_opacity(self, value):
        """Background opacity of the pet bubbles in percent (30-100); text stays opaque."""
        try:
            value = max(30, min(100, int(value)))
        except (TypeError, ValueError):
            value = 100
        self.bubble_opacity = value
        self.bubble_opacity_slider.blockSignals(True)
        self.bubble_opacity_slider.setValue(value)
        self.bubble_opacity_slider.blockSignals(False)
        self.bubble_opacity_text.setText(f"말풍선 투명도 · 배경 {value}%" + (" 불투명" if value == 100 else ""))
        if not self.smoke:
            self.settings.setValue("pet/bubble_opacity", value)
        self.restore_button.bubble.invalidate()

    def billing_record(self, key):
        try:
            record = json.loads(self.settings.value("billing/" + key, "null"))
        except (TypeError, ValueError):
            return None
        return record if next_payment(record) else None

    def payment_record(self, key):
        """The manual renewal date, else the paid-until date read from a Codex login."""
        record = self.billing_record(key)
        renews = self.meta.get(key, {}).get("renews")
        if record is None and isinstance(renews, str) and next_payment({"date": renews, "period": "once"}):
            record = {"date": renews, "period": "once", "auto": True}
        return record

    def price_override(self, key):
        value = self.settings.value("price/" + key)
        return None if value in (None, "") else parse_price(value)

    def plan_price(self, key):
        meta = self.meta.get(key, {})
        return list_price(self.account(key)["kind"], meta.get("plan"), meta.get("tier"))

    def update_billing(self):
        self.billing_day = datetime.now().date()
        for key, card in self.cards.items():
            manual, record = self.billing_record(key), self.payment_record(key)
            card.billing.setText(payment_summary(record, self.billing_day))
            card.price.setText(price_summary(self.price_override(key), self.plan_price(key)))
            card.billing.setToolTip("이 카드에 직접 설정한 결제 예정일" if manual else
                                    "ChatGPT 로그인 정보의 구독 만료일" if record else "서비스에서 확인한 결제일을 직접 설정하세요")
            card.billing_button.setText("수정" if manual or self.price_override(key) is not None else "설정")

    def edit_billing(self, key):
        dialog = BillingDialog(self, account_title(self.account(key)), self.billing_record(key),
                               self.price_override(key), self.plan_price(key))
        if dialog.exec() == BillingDialog.Accepted:
            self.save_price(key, dialog.price())
            self.save_billing(key, dialog.selection())
        dialog.deleteLater()

    def save_price(self, key, price):
        if price is None:
            self.settings.remove("price/" + key)
        else:
            self.settings.setValue("price/" + key, f"{price:g}")

    def save_billing(self, key, record):
        if record is None:
            self.settings.remove("billing/" + key)
        else:
            self.settings.setValue("billing/" + key, json.dumps(record))
        self.update_billing()

    def plan_name(self, key):
        """Short plan name for the card badge ("" when unknown) and whether the user typed it."""
        kind = self.account(key)["kind"]
        meta = self.meta.get(key, {})
        manual = self.settings.value("antigravity_plan", "") if kind == "antigravity" else ""
        if manual:
            return manual, True
        raw = meta.get("plan")
        if not (isinstance(raw, str) and raw.strip()):
            return "", False
        name = PLAN_NAMES.get(kind, {}).get(raw, raw)
        tier = meta.get("tier") if isinstance(meta.get("tier"), str) else ""
        if kind == "claude" and raw == "max":
            name += next((" " + size for size in ("20x", "5x") if size in tier), "")
        return name, False

    def plan_text(self, key):
        name, manual = self.plan_name(key)
        if manual:
            return f"플랜 · {name} (직접 설정)"
        if not name:
            return "플랜 정보 미제공" if self.account(key)["kind"] not in ("claude", "codex", "copilot") else "플랜 확인 안 됨"
        return "플랜 · " + " · ".join(v for v in (name, self.meta.get(key, {}).get("org")) if v)

    def show_plan(self, key):
        meta = self.meta.get(key, {})
        account, org = (meta.get(name) if isinstance(meta.get(name), str) else "" for name in ("account", "org"))
        name, manual = self.plan_name(key)
        card = self.cards[key]
        card.plan_badge.setText(name)
        card.plan_badge.setVisible(bool(name))
        status = "직접 설정한 플랜" if manual else "" if name else self.plan_text(key)
        card.plan.setText(" · ".join(v for v in (status, account, org) if v))
        card.plan.setVisible(bool(card.plan.text()))
        raw = meta.get("plan")
        tip = "사용자가 입력한 플랜" if manual else f"서비스 응답: {raw}" if raw else "한도만으로 플랜을 추정하지 않습니다."
        card.plan.setToolTip(tip)
        card.plan_badge.setToolTip(tip)

    def edit_antigravity_plan(self):
        value, accepted = QInputDialog.getText(
            self, "Antigravity 플랜", "사용 중인 플랜 이름 (예: Google AI Pro)\n비워 두면 자동 조회로 돌아갑니다.",
            text=self.settings.value("antigravity_plan", ""))
        if accepted:
            self.settings.setValue("antigravity_plan", value.strip()[:100])
            for key in self.cards:
                self.show_plan(key)

    @staticmethod
    def autostart_path():
        return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "autostart/ai-quota-widget.desktop"

    def autostart_enabled(self):
        if not WINDOWS:
            return self.autostart_path().exists()
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY) as key:
                winreg.QueryValueEx(key, APP_ID)
            return True
        except OSError:
            return False

    def set_autostart(self, enabled):
        try:
            path = self.autostart_path()
            if WINDOWS:
                # The per-user Run key; pythonw keeps a console window from opening at login.
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY) as key:
                    if enabled:
                        pythonw = Path(sys.executable).with_name("pythonw.exe")
                        command = f'"{pythonw if pythonw.is_file() else sys.executable}" "{Path(__file__).resolve()}"'
                        winreg.SetValueEx(key, APP_ID, 0, winreg.REG_SZ, command)
                    else:
                        try:
                            winreg.DeleteValue(key, APP_ID)
                        except FileNotFoundError:
                            pass
            elif enabled:
                path.parent.mkdir(parents=True, exist_ok=True)
                script = Path(__file__).resolve()
                path.write_text(desktop_entry(sys.executable, script), encoding="utf-8")
            else:
                path.unlink(missing_ok=True)
        except OSError:
            self.auto.blockSignals(True)
            self.auto.setChecked(not enabled)
            self.auto.blockSignals(False)
            self.note.setText("자동 시작 설정 저장 실패 · 폴더 권한 확인")
            self.note.show()

    def toggle_collapsed(self):
        self.fold_transition.finish()
        source = self.restore_button if self.collapsed else self.collapse_button
        animate = source.pointer_activation and not self.reduce_motion.isChecked()
        large_rect = self.geometry() if not self.collapsed else self.expanded_rect
        small_rect = self.geometry() if self.collapsed else None
        snapshot = self.grab() if not self.collapsed and animate else None
        if not self.collapsed:
            self.expanded_geometry = self.saveGeometry()
            self.expanded_rect = self.geometry()
            self.page_motion.stop()
            self.page_opacity.hide()
            self.surface.hide()
            self.layout().setContentsMargins(6, 6, 6, 6)
            self.restore_button.show()
            self.setMinimumSize(0, 0)
            self.setFixedSize(108, 108)
            self.collapsed = True
            self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
            self.setAttribute(Qt.WA_QuitOnClose, True)
            self.setWindowOpacity(1)
            self.move(self.expanded_rect.topLeft())
        else:
            self.restore_button.hide()
            self.setMaximumSize(16777215, 16777215)
            self.setMinimumSize(360, 440)
            self.layout().setContentsMargins(12, 12, 12, 12)
            self.surface.show()
            self.collapsed = False
            self.setGeometry(self.expanded_rect)
            self.fit_on_screen()
            large_rect = self.geometry()
            self.set_transparency(self.opacity_slider.value())
        self.show()
        self.raise_()
        self.activateWindow()
        target = self.restore_button if self.collapsed else self.collapse_button
        target.setFocus()
        target.motion.stop()
        target.set_scale(0.97 if animate else 1.0)
        if animate:
            target.animate_scale(1.0)
            self.layout().activate()
            self.fold_transition.begin(snapshot if self.collapsed else self.grab(), large_rect,
                                       self.geometry() if self.collapsed else small_rect, not self.collapsed)
        self.update_clock()

    def bring_to_front(self):
        if self.collapsed:
            self.toggle_collapsed()
        self.showNormal()
        self.fit_on_screen()
        self.raise_()
        self.activateWindow()

    def fit_on_screen(self):
        screen = QApplication.screenAt(self.frameGeometry().center()) or QApplication.primaryScreen()
        area = screen.availableGeometry()
        self.resize(min(self.width(), area.width()), min(self.height(), area.height()))
        self.move(max(area.left(), min(self.x(), area.right() - self.width() + 1)),
                  max(area.top(), min(self.y(), area.bottom() - self.height() + 1)))

    def refresh(self):
        if self.jobs:
            return
        self.quota_failed = False
        for account in self.accounts:
            self.fetch_account(account)
        if self.jobs:
            self.restore_button.set_status(7)

    def fetch_account(self, account):
        if account["kind"] not in PROVIDERS:
            return
        job = Fetch(account, self)
        job.result.connect(self.received)
        job.finished.connect(self.finished)
        self.jobs.append(job)
        self.refresh_button.setEnabled(False)
        job.start()

    def received(self, key, snapshot, error):
        # A removed account's late result is dropped.
        if key not in self.cards or self.account(key) is None:
            return
        card = self.cards[key]
        card.update_result(snapshot["rows"] if snapshot else None, error)
        self.quota_failed = any(other.error for other in self.cards.values())
        self.update_quota_list()
        remaining = card.data[0]["remaining"] if card.data else None
        self.pet_quotas[key] = "조회 실패" if error else f"{remaining:g}% 남음" if remaining is not None else "무제한"
        if not error:
            self.pet_low[key] = any(isinstance(row.get("remaining"), (int, float)) and row["remaining"] <= 20
                                    for row in snapshot["rows"])
            self.meta[key] = {name: value for name, value in snapshot.items() if name != "rows"}
            self.updated.setText(datetime.now().strftime("%H:%M 갱신") + " · 3분 간격")
            self.notifications.quota(key, account_title(self.account(key)), snapshot["rows"])
            self.update_billing()
        self.show_plan(key)

    def finished(self):
        job = self.sender()
        self.jobs.remove(job)
        job.deleteLater()
        if job.key in self.pending_deletes and not any(other.key == job.key for other in self.jobs):
            path = self.pending_deletes.pop(job.key)
            try:
                remove_profile(path)
            except OSError:
                self.profile_delete_failed(path)
        self.refresh_button.setEnabled(not self.jobs)
        if not self.jobs:
            self.restore_button.set_status(5 if self.quota_failed else 8)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            edges = self.resize_edges(event.position())
            if edges:
                self.windowHandle().startSystemResize(edges)
            elif event.position().y() < 78:
                self.windowHandle().startSystemMove()
        super().mousePressEvent(event)

    def moveEvent(self, event):
        super().moveEvent(event)
        self.geometry_timer.start()
        if getattr(self, "collapsed", False) and self.restore_button.bubble.isVisible():
            self.restore_button.bubble.reposition()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.geometry_timer.start()

    def save_geometry(self):
        # Collapsing and expanding are synchronous, so the debounced save never sees the pet's interim size.
        if self.smoke:
            return
        if self.pages.currentIndex() != 2:
            self.settings.setValue(self.settings_prefix + "feature_size", self.expanded_rect.size() if self.collapsed else self.size())
        self.settings.setValue(self.settings_prefix + "geometry", self.expanded_geometry if self.collapsed else self.saveGeometry())

    def resize_edges(self, point):
        edges = Qt.Edges()
        if self.collapsed:
            return edges
        if point.x() < 12:
            edges |= Qt.LeftEdge
        elif point.x() >= self.width() - 12:
            edges |= Qt.RightEdge
        if point.y() < 12:
            edges |= Qt.TopEdge
        elif point.y() >= self.height() - 12:
            edges |= Qt.BottomEdge
        return edges

    def mouseMoveEvent(self, event):
        edges = self.resize_edges(event.position())
        if edges in (Qt.TopEdge | Qt.LeftEdge, Qt.BottomEdge | Qt.RightEdge):
            cursor = Qt.SizeFDiagCursor
        elif edges in (Qt.TopEdge | Qt.RightEdge, Qt.BottomEdge | Qt.LeftEdge):
            cursor = Qt.SizeBDiagCursor
        elif edges & (Qt.LeftEdge | Qt.RightEdge):
            cursor = Qt.SizeHorCursor
        elif edges:
            cursor = Qt.SizeVerCursor
        else:
            cursor = Qt.ArrowCursor
        self.setCursor(cursor)
        super().mouseMoveEvent(event)

    def closeEvent(self, event):
        if self.calendar.job and not getattr(self.calendar.job, "read_only", False):
            message = "Google 작업 완료 후 닫아 주세요. 로그인 대기는 최대 3분입니다."
            self.calendar.status.setText(message)
            # The calendar status is only visible on its page.
            self.note.setText(message)
            self.note.show()
            event.ignore()
            return
        self.calendar.timer.stop()
        self.fold_transition.finish()
        self.fold_transition.close()
        self.calendar.day_timer.stop()
        self.geometry_timer.stop()
        self.save_geometry()
        self.timer.stop()
        self.clock_timer.stop()
        self.activity_timer.stop()
        # An unfinished login registers nothing; its pending profile folder is removed.
        for login in self.logins:
            login.cancel()
        # Hide and stop answering activations before waiting: a relaunch then waits for the lock.
        # Qt still emits lastWindowClosed once the close is accepted.
        self.hide()
        if self.activation_server is not None:
            self.activation_server.close()
        if self.activity_job is not None:
            self.activity_job.wait()
        if self.calendar.job is not None:
            self.calendar.job.wait()
        # Workers have a 30-second deadline; retain their QObjects until they finish.
        for job in self.jobs:
            job.wait()
        event.accept()


def main():
    parser = argparse.ArgumentParser()
    appearance = parser.add_mutually_exclusive_group()
    appearance.add_argument("--compact", action="store_true", help="Open the compact widget (default)")
    appearance.add_argument("--desktop", action="store_true", help="Open the optional desktop dashboard")
    parser.add_argument("--check", action="store_true", help="Read live quotas without opening a window")
    parser.add_argument("--smoke", metavar="PNG", help="Render the real widget offscreen, then exit")
    parser.add_argument("--theme", choices=THEMES, help="Initial appearance")
    args = parser.parse_args()
    if args.check:
        failed = False
        for account in load_accounts(QSettings("wego", "ai-quota-widget")):
            if account["kind"] not in PROVIDERS:
                continue
            head = {"account": account["id"], "kind": account["kind"], "label": account_title(account)}
            try:
                print(json.dumps({**head, **PROVIDERS[account["kind"]](account)}, ensure_ascii=False))
            except Exception as error:
                failed = True
                print(json.dumps({**head, "error": str(error) if isinstance(error, QuotaError) else "Invalid response"},
                                 ensure_ascii=False))
        return int(failed)
    app = QApplication(sys.argv[:1])
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_NAME)
    font = QFont()
    font.setFamilies(["Noto Sans CJK KR", "Malgun Gothic"])
    font.setPointSize(10)
    app.setFont(font)
    # Keep one desktop instance. No quota data or credentials written here.
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", Path.home() / ".cache"))
    runtime.mkdir(parents=True, exist_ok=True)
    # Windows local sockets are named pipes: a plain, machine-wide name, so it carries the lock folder's hash
    # to pair each pipe with its lock.
    pipe = f"ai-quota-widget-{getpass.getuser()}-{zlib.crc32(str(runtime.resolve()).encode()):08x}"
    socket_path = pipe if WINDOWS else runtime / "ai-quota-widget.sock"
    mode = "desktop" if args.desktop else "compact"
    with (runtime / ("ai-quota-widget-smoke.lock" if args.smoke else "ai-quota-widget.lock")).open("w") as lock:
        # A starting, closing or mode-switching instance holds the lock without answering "ok".
        deadline = time.monotonic() + 35
        while True:
            try:
                if WINDOWS:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (BlockingIOError, PermissionError):
                if args.smoke or activate_existing(socket_path, mode) == "ok":
                    return 0
                if time.monotonic() > deadline:
                    QMessageBox.warning(None, APP_NAME, "기존 위젯에 연결하지 못했습니다.\n기존 위젯을 종료한 뒤 다시 실행해 주세요.")
                    return 1
                time.sleep(0.2)
        if args.desktop:
            from desktop import DesktopWindow
            widget = DesktopWindow(smoke=bool(args.smoke))
        else:
            widget = Widget(smoke=bool(args.smoke))
        if args.theme:
            widget.set_theme(args.theme)
        widget.show()
        if not args.smoke:
            server = listen_for_activation(widget, socket_path, mode)
            widget.bring_to_front()
        if args.smoke:
            widget.resize(1160, 800) if args.desktop else widget.resize(430, 780)
            def capture():
                if widget.jobs:
                    QTimer.singleShot(100, capture)
                    return
                widget.grab().save(args.smoke)
                widget.close()
                app.quit()
            QTimer.singleShot(100, capture)
        result = app.exec()
        if not args.smoke:
            server.close()
        return result


if __name__ == "__main__":
    sys.exit(main())
