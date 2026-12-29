"""Kivy user interface for the Glory2Yah native offline-first app.

Only the standard Kivy toolkit is used (no KivyMD version coupling).  Every
screen renders from the device snapshot cache first, so the app opens and is
usable with no network; the background :class:`SyncEngine` refreshes snapshots
and replays the outbox as soon as connectivity returns.
"""
from __future__ import annotations

import os
import sys
import threading
import time

from kivy.app import App
from kivy.clock import Clock
from kivy.core.window import Window
from kivy.graphics import Color, Rectangle, RoundedRectangle
from kivy.metrics import dp, sp
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.gridlayout import GridLayout
from kivy.uix.label import Label
from kivy.uix.screenmanager import NoTransition, Screen, ScreenManager
from kivy.uix.scrollview import ScrollView
from kivy.uix.spinner import Spinner
from kivy.uix.textinput import TextInput

from .api import G2YClient
from .config import load_config
from .errors import AuthRequired
from .store import LocalStore
from .sync import SyncEngine

# ------------------------------------------------------------------ palette
BG = (0.949, 0.961, 0.945, 1.0)
CARD = (1.0, 1.0, 1.0, 1.0)
PRIMARY = (0.043, 0.420, 0.227, 1.0)
PRIMARY_SOFT = (0.890, 0.953, 0.914, 1.0)
ACCENT = (0.949, 0.718, 0.020, 1.0)
TEXT = (0.078, 0.137, 0.110, 1.0)
MUTED = (0.357, 0.420, 0.388, 1.0)
LINE = (0.863, 0.894, 0.871, 1.0)
DANGER = (0.706, 0.137, 0.094, 1.0)
WHITE = (1.0, 1.0, 1.0, 1.0)
ONLINE_FG = (0.780, 0.960, 0.820, 1.0)
OFFLINE_FG = (1.0, 0.860, 0.550, 1.0)

MAP_TAB = {
    "feed": "feed",
    "mache": "mache",
    "wallet": "wallet",
    "konferans": "konferans",
    "more": "more",
    "wifi": "more",
    "mennen": "more",
    "notifications": "more",
    "outbox": "more",
}

CATEGORIES = [
    ("Tout kategory", "all"),
    ("Elektwonik", "electronics"),
    ("Mòd", "fashion"),
    ("Kay", "home"),
    ("Bote", "beauty"),
    ("Espò", "sports"),
    ("Manje", "food"),
    ("Liv", "books"),
    ("Jwèt", "toys"),
    ("Machin", "automotive"),
    ("Lòt", "other"),
]
SORTS = [
    ("Pi resan", "recent"),
    ("Pri pi ba", "price_low"),
    ("Pri pi wo", "price_high"),
    ("Popilè", "popular"),
]


# ------------------------------------------------------------------ helpers
def format_ago(ts):
    if not ts:
        return "janm"
    try:
        delta = max(0, int(time.time() - float(ts)))
    except (TypeError, ValueError):
        return "?"
    if delta < 60:
        return "kounye a"
    if delta < 3600:
        return f"{delta // 60} min"
    if delta < 86400:
        return f"{delta // 3600} è"
    return f"{delta // 86400} jou"


def fmt_money(value):
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "--"
    if num.is_integer():
        return f"{int(num):,} Gk"
    return f"{num:,.2f} Gk"


def fmt_ts(value):
    if not value:
        return "--"
    text = str(value)
    return text[:16].replace("T", " ")


def _clear(layout):
    layout.clear_widgets()


class AutoLabel(Label):
    """Label that wraps to its width and reports its own height."""

    def __init__(self, text="", **kwargs):
        kwargs.setdefault("halign", "left")
        kwargs.setdefault("valign", "top")
        kwargs.setdefault("size_hint_y", None)
        kwargs.setdefault("color", TEXT)
        kwargs.setdefault("font_size", sp(14))
        super().__init__(text=str(text or ""), **kwargs)
        self.bind(width=self._on_width, texture_size=self._on_texture)
        self._on_width()
        self._on_texture()

    def _on_width(self, *args):
        self.text_size = (max(dp(20), self.width), None)

    def _on_texture(self, *args):
        self.height = max(dp(18), self.texture_size[1])


class HLabel(Label):
    """Single-line label aligned left/right inside horizontal rows."""

    def __init__(self, text="", size=None, **kwargs):
        if size is not None and "font_size" not in kwargs:
            kwargs["font_size"] = sp(size)
        kwargs.setdefault("color", TEXT)
        kwargs.setdefault("font_size", sp(13))
        kwargs.setdefault("halign", "left")
        kwargs.setdefault("valign", "middle")
        kwargs.setdefault("size_hint_y", 1)
        super().__init__(text=str(text or ""), **kwargs)
        self.bind(size=self._on_size)

    def _on_size(self, *args):
        self.text_size = (max(1, self.width), max(1, self.height))


class Card(BoxLayout):
    """Auto-height rounded card."""

    def __init__(self, bg=CARD, radius=14, pad=12, spacing=6, **kwargs):
        kwargs.setdefault("size_hint_y", None)
        super().__init__(
            orientation="vertical",
            padding=dp(pad),
            spacing=dp(spacing),
            **kwargs,
        )
        self._bg = bg
        with self.canvas.before:
            self._color = Color(*bg)
            self._rect = RoundedRectangle(radius=[dp(radius)])
        self.bind(
            pos=self._sync_canvas,
            size=self._sync_canvas,
            minimum_height=self._sync_height,
        )
        self._sync_canvas()
        self._sync_height()

    def _sync_canvas(self, *args):
        self._rect.pos = self.pos
        self._rect.size = self.size

    def _sync_height(self, *args):
        self.height = self.minimum_height


class FlatButton(Button):
    def __init__(self, text="", bg=PRIMARY, fg=WHITE, **kwargs):
        kwargs.setdefault("background_normal", "")
        kwargs.setdefault("background_down", "")
        kwargs.setdefault("background_color", bg)
        kwargs.setdefault("color", fg)
        kwargs.setdefault("bold", True)
        kwargs.setdefault("size_hint_y", None)
        kwargs.setdefault("height", dp(44))
        kwargs.setdefault("font_size", sp(13.5))
        super().__init__(text=str(text), **kwargs)


def make_input(hint="", password=False, **kwargs):
    kwargs.setdefault("multiline", False)
    kwargs.setdefault("size_hint_y", None)
    kwargs.setdefault("height", dp(44))
    kwargs.setdefault("padding", [dp(10), dp(10), dp(10), dp(10)])
    kwargs.setdefault("background_color", WHITE)
    kwargs.setdefault("foreground_color", TEXT)
    kwargs.setdefault("cursor_color", PRIMARY)
    kwargs.setdefault("hint_text_color", MUTED)
    kwargs.setdefault("font_size", sp(14))
    return TextInput(hint_text=hint, password=password, **kwargs)


def make_scroll():
    scroll = ScrollView(do_scroll_x=False, bar_width=dp(4))
    grid = GridLayout(
        cols=1,
        size_hint_y=None,
        spacing=dp(10),
        padding=[dp(12), dp(8), dp(12), dp(14)],
    )
    grid.bind(minimum_height=grid.setter("height"))
    scroll.add_widget(grid)
    return scroll, grid


def make_header(title, subtitle=None, back=None, root=None):
    box = BoxLayout(
        orientation="vertical",
        size_hint_y=None,
        padding=[dp(14), dp(8), dp(14), dp(2)],
        spacing=dp(2),
    )
    box.bind(minimum_height=box.setter("height"))
    row = BoxLayout(
        orientation="horizontal",
        size_hint_y=None,
        height=dp(36),
        spacing=dp(8),
    )
    if back and root is not None:
        row.add_widget(FlatButton(
            "Retounen",
            bg=LINE,
            fg=TEXT,
            size_hint_x=None,
            width=dp(88),
            height=dp(34),
            font_size=sp(12),
            on_release=lambda *a: root.open_screen(back),
        ))
    title_label = HLabel(title, bold=True, font_size=sp(20), color=TEXT)
    title_label.size_hint_x = 1
    row.add_widget(title_label)
    box.add_widget(row)
    if subtitle:
        box.add_widget(AutoLabel(subtitle, font_size=sp(12), color=MUTED))
    return box


def info_label():
    return AutoLabel("", font_size=sp(12), color=MUTED)


def message_card(text):
    card = Card()
    card.add_widget(AutoLabel(text, font_size=sp(13), color=MUTED))
    return card


def price_row(left, right):
    row = BoxLayout(
        orientation="horizontal",
        size_hint_y=None,
        height=dp(24),
        spacing=dp(8),
    )
    row.add_widget(HLabel(left, size=13.5, bold=True, color=PRIMARY))
    row.add_widget(HLabel(right, size=11.5, color=MUTED, halign="right"))
    return row


def build_ad_card(ad, on_add=None):
    ad = ad if isinstance(ad, dict) else {}
    card = Card()
    card.add_widget(AutoLabel(ad.get("title") or "San tit", font_size=sp(15), bold=True))
    price_val = ad.get("price_gkach")
    price_text = fmt_money(price_val) if price_val not in (None, "", 0) else "Pibliye"
    meta = []
    if ad.get("category"):
        meta.append(str(ad.get("category")))
    if ad.get("created_at"):
        meta.append(str(ad.get("created_at"))[:10])
    if ad.get("view_count") is not None:
        meta.append(f"{ad.get('view_count')} vyè")
    card.add_widget(price_row(price_text, " • ".join(meta)))
    desc = (ad.get("description") or "").strip()
    if desc:
        if len(desc) > 320:
            desc = desc[:317].rstrip() + "..."
        card.add_widget(AutoLabel(desc, font_size=sp(12.5), color=MUTED))
    if on_add is not None:
        card.add_widget(FlatButton(
            "Ajoute nan panier",
            height=dp(38),
            font_size=sp(13),
            on_release=lambda *a: on_add(ad),
        ))
    return card


def _padded(widget, pad_x=14):
    box = BoxLayout(size_hint_y=None)
    box.bind(minimum_height=box.setter("height"))
    widget.size_hint_y = None
    box.add_widget(widget)
    return box


# --------------------------------------------------------------- top / nav
class TopBar(BoxLayout):
    def __init__(self, root, **kwargs):
        super().__init__(
            orientation="horizontal",
            size_hint_y=None,
            height=dp(58),
            padding=[dp(12), dp(8), dp(10), dp(8)],
            spacing=dp(6),
            **kwargs,
        )
        self.root = root
        with self.canvas.before:
            self._color = Color(*PRIMARY)
            self._rect = Rectangle(pos=self.pos, size=self.size)
        self.bind(pos=self._sync, size=self._sync)

        title = HLabel("Glory2Yah", bold=True, font_size=sp(18), color=WHITE)
        title.size_hint_x = 1
        self.add_widget(title)

        self.status_label = Label(
            text="...",
            color=WHITE,
            font_size=sp(12),
            bold=True,
            halign="right",
            valign="middle",
            size_hint_x=None,
            width=dp(100),
        )
        self.status_label.bind(size=lambda *a: setattr(
            self.status_label, "text_size", (self.status_label.width, self.status_label.height)
        ))
        self.add_widget(self.status_label)

        self.sync_button = FlatButton(
            "Sync",
            bg=ACCENT,
            fg=TEXT,
            size_hint_x=None,
            width=dp(58),
            height=dp(38),
            font_size=sp(12.5),
            on_release=lambda *a: self.root.trigger_sync(),
        )
        self.add_widget(self.sync_button)

    def _sync(self, *args):
        self._rect.pos = self.pos
        self._rect.size = self.size


class BottomNav(BoxLayout):
    TABS = (
        ("feed", "Akèy"),
        ("mache", "Mache"),
        ("wallet", "Bous"),
        ("konferans", "Konf."),
        ("more", "Plis"),
    )

    def __init__(self, root, **kwargs):
        super().__init__(
            orientation="horizontal",
            size_hint_y=None,
            height=dp(58),
            padding=[dp(4), dp(4), dp(4), dp(4)],
            spacing=dp(2),
            **kwargs,
        )
        self.root = root
        with self.canvas.before:
            self._color = Color(*CARD)
            self._rect = Rectangle(pos=self.pos, size=self.size)
        self.bind(pos=self._sync, size=self._sync)
        self.buttons = {}
        for name, label in self.TABS:
            btn = FlatButton(
                label,
                bg=CARD,
                fg=MUTED,
                height=dp(48),
                font_size=sp(12),
                on_release=lambda *a, n=name: self.root.switch_tab(n),
            )
            self.buttons[name] = btn
            self.add_widget(btn)

    def _sync(self, *args):
        self._rect.pos = self.pos
        self._rect.size = self.size

    def set_active(self, screen_name):
        active = MAP_TAB.get(screen_name)
        for name, btn in self.buttons.items():
            if name == active:
                btn.background_color = PRIMARY_SOFT
                btn.color = PRIMARY
            else:
                btn.background_color = CARD
                btn.color = MUTED


class ToastBar(BoxLayout):
    def __init__(self, **kwargs):
        super().__init__(
            orientation="horizontal",
            size_hint_y=None,
            height=0,
            padding=[dp(12), 0, dp(12), 0],
            **kwargs,
        )
        self._label = Label(
            text="",
            color=WHITE,
            font_size=sp(12.5),
            bold=True,
            halign="center",
            valign="middle",
        )
        self._label.bind(size=lambda *a: setattr(
            self._label, "text_size", (self._label.width, self._label.height)
        ))
        self.add_widget(self._label)
        with self.canvas.before:
            self._color = Color(*PRIMARY)
            self._rect = Rectangle(pos=self.pos, size=self.size)
        self.bind(pos=self._sync, size=self._sync)
        self._clock = None

    def _sync(self, *args):
        self._rect.pos = self.pos
        self._rect.size = self.size

    def show(self, message, error=False):
        self._color.rgba = DANGER if error else PRIMARY
        self._label.text = str(message or "")
        self.height = dp(40)
        if self._clock is not None:
            self._clock.cancel()
        self._clock = Clock.schedule_once(lambda dt: self.hide(), 3.8)

    def hide(self):
        self.height = 0
        self._label.text = ""


# ------------------------------------------------------------------ screens
class BaseScreen(Screen):
    def __init__(self, root, name, **kwargs):
        super().__init__(name=name, **kwargs)
        self.root = root
        self.app = root.app
        self.store = root.store
        self.client = root.client
        self.engine = root.engine

    def on_pre_enter(self, *args):
        self.render_cache()

    def render_cache(self):
        pass


class LoginScreen(BaseScreen):
    def __init__(self, root):
        super().__init__(root, "login")
        self._submitting = False
        outer = BoxLayout(orientation="vertical")
        scroll = ScrollView(do_scroll_x=False)
        form = GridLayout(cols=1, size_hint_y=None, spacing=dp(10),
                          padding=[dp(20), dp(26), dp(20), dp(20)])
        form.bind(minimum_height=form.setter("height"))

        brand = AutoLabel("Glory2Yah", font_size=sp(32), bold=True,
                          color=PRIMARY, halign="center")
        tag = AutoLabel(
            "Aplikasyon natif Kivy • li offline, aji online",
            font_size=sp(13), color=MUTED, halign="center",
        )
        card = Card(pad=16, spacing=10)
        card.add_widget(AutoLabel("Konekte", font_size=sp(18), bold=True))
        self.identifier = make_input("WhatsApp oswa pseudo")
        self.password = make_input("Modpas", password=True)
        self.password.bind(on_text_validate=lambda *a: self._submit())
        self.error = AutoLabel("", font_size=sp(12.5), color=DANGER)
        self.button = FlatButton("Konekte", on_release=lambda *a: self._submit())
        card.add_widget(self.identifier)
        card.add_widget(self.password)
        card.add_widget(self.error)
        card.add_widget(self.button)
        note = AutoLabel(
            "Koneksyon, kòd OTP ak peman mande entènèt. Modpas ou pa janm "
            "sere sou aparèy la. Aksyon ou fè offline yo rete nan ke a epi yo "
            "voye lè entènèt retounen.",
            font_size=sp(12), color=MUTED,
        )
        form.add_widget(brand)
        form.add_widget(tag)
        form.add_widget(card)
        form.add_widget(note)
        scroll.add_widget(form)
        outer.add_widget(scroll)
        self.add_widget(outer)

    def _submit(self):
        if self._submitting:
            return
        ident = self.identifier.text.strip()
        pwd = self.password.text
        if not ident or not pwd:
            self.error.text = "Antre idantifyan ak modpas ou."
            return
        self._submitting = True
        self.error.text = ""
        self.button.text = "Ap konekte..."
        self.button.disabled = True

        def work():
            return self.root.client.login(ident, pwd)

        def done(result, error):
            self._submitting = False
            self.button.text = "Konekte"
            self.button.disabled = False
            self.password.text = ""
            if error is not None:
                self.error.text = str(error)
                self.root.show_toast(str(error), error=True)
                return
            self.root.on_logged_in(result)

        self.root.run_async(work, done)


class FeedScreen(BaseScreen):
    def __init__(self, root):
        super().__init__(root, "feed")
        layout = BoxLayout(orientation="vertical")
        layout.add_widget(make_header(
            "Akèy",
            "Pòs ak anons piblik yo — done sove disponib offline",
        ))
        self.info = info_label()
        layout.add_widget(self._wrap_info())
        self.scroll, self.grid = make_scroll()
        layout.add_widget(self.scroll)
        self.add_widget(layout)

    def _wrap_info(self):
        box = BoxLayout(size_hint_y=None, padding=[dp(14), dp(0), dp(14), dp(4)])
        box.bind(minimum_height=box.setter("height"))
        box.add_widget(self.info)
        return box

    def render_cache(self):
        _clear(self.grid)
        snap = self.store.get_snapshot("public/feed")
        if snap is None:
            self.info.text = "Pa gen done sove. Klike Sync lè ou online."
            self.grid.add_widget(message_card(
                "Feed la ap parèt isit la apre premye senkronizasyon an."
            ))
            return
        payload = snap["payload"]
        ads = payload.get("ads") if isinstance(payload, dict) else payload
        ads = ads if isinstance(ads, list) else []
        self.info.text = f"{len(ads)} pòs • mizajou {format_ago(snap['fetched_at'])}"
        if not ads:
            self.grid.add_widget(message_card("Pa gen pòs pou kounye a."))
            return
        for ad in ads:
            self.grid.add_widget(build_ad_card(ad))


class MacheScreen(BaseScreen):
    def __init__(self, root):
        super().__init__(root, "mache")
        self._ready = False
        self._loading = False
        layout = BoxLayout(orientation="vertical")
        layout.add_widget(make_header(
            "Mache",
            "Pwodui apwouve yo — ajoute nan panier menm offline",
        ))

        filters = BoxLayout(
            orientation="horizontal",
            size_hint_y=None,
            height=dp(44),
            padding=[dp(12), dp(2), dp(12), dp(2)],
            spacing=dp(8),
        )
        self.category_map = {label: cid for label, cid in CATEGORIES}
        self.sort_map = {label: sid for label, sid in SORTS}
        self.category_spinner = Spinner(
            text=CATEGORIES[0][0],
            values=[label for label, _ in CATEGORIES],
            background_normal="",
            background_color=CARD,
            color=TEXT,
            font_size=sp(12.5),
            size_hint=(1.25, None),
            height=dp(38),
        )
        self.sort_spinner = Spinner(
            text=SORTS[0][0],
            values=[label for label, _ in SORTS],
            background_normal="",
            background_color=CARD,
            color=TEXT,
            font_size=sp(12.5),
            size_hint=(1.0, None),
            height=dp(38),
        )
        self.category_spinner.bind(on_text=self._on_filter_change)
        self.sort_spinner.bind(on_text=self._on_filter_change)
        filters.add_widget(self.category_spinner)
        filters.add_widget(self.sort_spinner)
        layout.add_widget(filters)

        self.info = info_label()
        info_box = BoxLayout(size_hint_y=None, padding=[dp(14), dp(0), dp(14), dp(4)])
        info_box.bind(minimum_height=info_box.setter("height"))
        info_box.add_widget(self.info)
        layout.add_widget(info_box)

        self.scroll, self.grid = make_scroll()
        layout.add_widget(self.scroll)
        self.add_widget(layout)
        self._ready = True

    def category_id(self):
        return self.category_map.get(self.category_spinner.text, "all")

    def sort_id(self):
        return self.sort_map.get(self.sort_spinner.text, "recent")

    def _on_filter_change(self, *args):
        if not self._ready:
            return
        self.render_cache()
        if self.store.get_snapshot(self._cache_key()) is None:
            self._ensure_loaded()

    def _cache_key(self):
        return f"public/mache/{self.category_id()}/{self.sort_id()}"

    def _ensure_loaded(self):
        if self._loading:
            return
        status = self.engine.status()
        if status.get("online") is not True:
            return
        self._loading = True
        self.root.load_mache(
            self.category_id(),
            self.sort_id(),
            on_done=self._load_finished,
        )

    def _load_finished(self):
        self._loading = False

    def _add(self, ad):
        ad_id = ad.get("ad_id") or ad.get("id")
        if ad_id:
            self.root.add_to_cart(ad_id, 1, label=ad.get("title") or "")

    def render_cache(self):
        _clear(self.grid)
        key = self._cache_key()
        snap = self.store.get_snapshot(key)
        cart_snap = self.store.get_snapshot("private/cart/count")
        cart_count = 0
        if cart_snap and isinstance(cart_snap.get("payload"), dict):
            cart_count = cart_snap["payload"].get("count", 0) or 0
        if snap is None:
            self.info.text = f"Panier: {cart_count} • pa gen done sove pou filtè sa a."
            self.grid.add_widget(message_card(
                "Chwazi 'Tout kategory' epi 'Pi resan', oswa senkronize lè ou online."
            ))
            if key == "public/mache/all/recent":
                self._ensure_loaded()
            return
        payload = snap["payload"]
        items = payload.get("products") if isinstance(payload, dict) else payload
        items = items if isinstance(items, list) else []
        self.info.text = (
            f"{len(items)} pwodui • panier: {cart_count} • "
            f"mizajou {format_ago(snap['fetched_at'])}"
        )
        if not items:
            self.grid.add_widget(message_card("Pa gen pwodui nan filtè sa a."))
            return
        for ad in items:
            ad = ad if isinstance(ad, dict) else {}
            can_buy = (ad.get("ad_type") == "sell")
            self.grid.add_widget(build_ad_card(
                ad, on_add=self._add if can_buy else None
            ))


class WalletScreen(BaseScreen):
    def __init__(self, root):
        super().__init__(root, "wallet")
        layout = BoxLayout(orientation="vertical")
        layout.add_widget(make_header(
            "Bous Gkach",
            "Balans ak revni ou — li disponib offline",
        ))
        self.scroll, self.grid = make_scroll()
        layout.add_widget(self.scroll)
        self.add_widget(layout)

    def render_cache(self):
        _clear(self.grid)
        bal_snap = self.store.get_snapshot("private/wallet/balance")
        sum_snap = self.store.get_snapshot("private/wallet/summary")
        balance = 0
        if bal_snap and isinstance(bal_snap.get("payload"), dict):
            balance = bal_snap["payload"].get("balance", 0) or 0
        card = Card(pad=16, spacing=4)
        card.add_widget(AutoLabel("Balans Gkach", font_size=sp(12.5), color=MUTED))
        card.add_widget(Label(
            text=fmt_money(balance),
            color=PRIMARY,
            bold=True,
            font_size=sp(30),
            halign="left",
            valign="middle",
            size_hint_y=None,
            height=dp(46),
        ))
        if bal_snap:
            card.add_widget(AutoLabel(
                f"Mizajou {format_ago(bal_snap['fetched_at'])}",
                font_size=sp(11.5), color=MUTED,
            ))
        else:
            card.add_widget(AutoLabel(
                "Pa gen done bous sove. Klike Sync lè ou online.",
                font_size=sp(12), color=MUTED,
            ))
        self.grid.add_widget(card)

        if sum_snap and isinstance(sum_snap.get("payload"), dict):
            data = sum_snap["payload"]
            rows = [
                ("Klik sou lyen yo", "total_clicks", False),
                ("Revni reward", "reward_earnings", True),
                ("Revni vant", "sales_earnings", True),
                ("Cashback", "cashback_earnings", True),
                ("Revni referans", "referral_earnings", True),
            ]
            summary_card = Card(pad=14, spacing=6)
            summary_card.add_widget(AutoLabel(
                "Rezime", font_size=sp(14), bold=True,
            ))
            for label, key, money in rows:
                value = data.get(key, 0)
                value_text = fmt_money(value) if money else str(value if value is not None else 0)
                row = BoxLayout(orientation="horizontal", size_hint_y=None,
                                height=dp(28), spacing=dp(8))
                row.add_widget(HLabel(label, size=13, color=MUTED))
                row.add_widget(HLabel(value_text, size=13, bold=True, halign="right"))
                summary_card.add_widget(row)
            summary_card.add_widget(AutoLabel(
                f"Mizajou {format_ago(sum_snap['fetched_at'])}",
                font_size=sp(11.5), color=MUTED,
            ))
            self.grid.add_widget(summary_card)

        note = Card(pad=14)
        note.add_widget(AutoLabel(
            "Transfè, retrè, peman ak renouvèlman pa janm mete nan ke offline — "
            "yo mande koneksyon dirèk pou balans ou pa janm double.",
            font_size=sp(12.5), color=MUTED,
        ))
        self.grid.add_widget(note)


class KonferansScreen(BaseScreen):
    def __init__(self, root):
        super().__init__(root, "konferans")
        outer = BoxLayout(orientation="vertical")
        scroll = ScrollView(do_scroll_x=False, bar_width=dp(4))
        body = GridLayout(cols=1, size_hint_y=None, spacing=dp(10),
                          padding=[0, 0, 0, dp(14)])
        body.bind(minimum_height=body.setter("height"))
        body.add_widget(make_header(
            "Konferans",
            "Verifye kòd yon sal — rezilta yo sove offline",
        ))

        check_card = Card(pad=14, spacing=8)
        check_card.add_widget(AutoLabel("Kòd sal la", font_size=sp(13), bold=True))
        row = BoxLayout(orientation="horizontal", size_hint_y=None,
                        height=dp(42), spacing=dp(8))
        self.code_input = make_input("Egz: AB1234", height=dp(42))
        self.code_input.bind(on_text_validate=lambda *a: self._check())
        row.add_widget(self.code_input)
        row.add_widget(FlatButton(
            "Verifye", size_hint_x=None, width=dp(94), height=dp(42),
            font_size=sp(13), on_release=lambda *a: self._check(),
        ))
        check_card.add_widget(row)
        self.result_label = AutoLabel(
            "Antre yon kòd sal pou verifye si li egziste.",
            font_size=sp(13), color=TEXT,
        )
        check_card.add_widget(self.result_label)
        body.add_widget(self._padded(check_card))

        recent_title = _section_title("Sal ou te verifye yo")
        body.add_widget(recent_title)
        self.recent_grid = GridLayout(cols=1, size_hint_y=None, spacing=dp(8),
                                      padding=[dp(12), 0, dp(12), 0])
        self.recent_grid.bind(minimum_height=self.recent_grid.setter("height"))
        body.add_widget(self.recent_grid)

        showcase_title = _section_title("Medya piblik Konferans")
        body.add_widget(showcase_title)
        self.showcase_grid = GridLayout(cols=1, size_hint_y=None, spacing=dp(8),
                                        padding=[dp(12), 0, dp(12), 0])
        self.showcase_grid.bind(minimum_height=self.showcase_grid.setter("height"))
        body.add_widget(self.showcase_grid)

        note = Card(pad=14)
        note.add_widget(AutoLabel(
            "Kreye sal, antre nan sal an dirèk ak peman/abònman mande entènèt. "
            "Kòd sal ou verifye deja rete disponib offline.",
            font_size=sp(12.5), color=MUTED,
        ))
        body.add_widget(self._padded(note))

        scroll.add_widget(body)
        outer.add_widget(scroll)
        self.add_widget(outer)

    @staticmethod
    def _padded(widget):
        box = BoxLayout(size_hint_y=None, padding=[dp(12), 0, dp(12), 0])
        box.bind(minimum_height=box.setter("height"))
        box.add_widget(widget)
        return box

    def _check(self):
        code = self.code_input.text.strip().upper()
        if not code:
            self.root.show_toast("Antre yon kòd sal.", error=True)
            return
        self.code_input.text = code
        self.result_label.text = f"Ap verifye {code}..."

        def work():
            return self.root.client.check_room(code)

        def done(result, error):
            if error is not None:
                self.result_label.text = str(error)
                self.root.on_task_error(error)
                return
            self._show_result(result)
            self.render_cache()

        self.root.run_async(work, done)

    def _show_result(self, res):
        data = res.get("result") if isinstance(res.get("result"), dict) else {}
        code = res.get("code", "")
        suffix = " (soti nan cache)" if res.get("from_cache") else ""
        if data.get("exists"):
            parts = [f"Sal {code}: egziste"]
            if data.get("access_mode"):
                parts.append(f"Aksè: {data['access_mode']}")
            if data.get("requires_code"):
                parts.append("Kòd aksè mande")
            if data.get("scheduled_at"):
                parts.append(f"Planifye: {str(data['scheduled_at'])[:16]}")
            if data.get("schedule_status"):
                parts.append(f"Estati: {data['schedule_status']}")
            self.result_label.text = " • ".join(parts) + suffix
        else:
            self.result_label.text = (
                f"Sal {code}: pa egziste oswa pa aktif{suffix}."
            )

    def render_cache(self):
        _clear(self.recent_grid)
        recent = self.store.get_meta("konferans_recent") or []
        if not isinstance(recent, list):
            recent = []
        shown = 0
        for code in recent[:8]:
            snap = self.store.get_snapshot(f"public/konferans/room/{code}")
            if not snap:
                continue
            data = snap["payload"] if isinstance(snap["payload"], dict) else {}
            status = "egziste" if data.get("exists") else "pa aktif"
            card = Card(pad=10, spacing=2)
            card.add_widget(price_row(
                str(code),
                f"{status} • {format_ago(snap['fetched_at'])}",
            ))
            if data.get("schedule_status"):
                card.add_widget(AutoLabel(
                    f"Orè: {data.get('schedule_status')}",
                    font_size=sp(12), color=MUTED,
                ))
            self.recent_grid.add_widget(card)
            shown += 1
        if not shown:
            self.recent_grid.add_widget(message_card(
                "Poko gen sal ki verifye sou aparèy la."
            ))

        _clear(self.showcase_grid)
        showcase = self.store.get_snapshot("public/konferans/showcase")
        media = []
        if showcase and isinstance(showcase.get("payload"), dict):
            media = showcase["payload"].get("media") or []
        if not media:
            self.showcase_grid.add_widget(message_card(
                "Pa gen medya piblik sove."
            ))
            return
        for item in media[:12]:
            item = item if isinstance(item, dict) else {}
            card = Card(pad=10, spacing=2)
            card.add_widget(AutoLabel(
                item.get("title") or "Medya", font_size=sp(13.5), bold=True,
            ))
            bits = [str(item.get("type") or "media")]
            if item.get("room"):
                bits.append(f"Sal: {item['room']}")
            if item.get("created"):
                bits.append(str(item["created"]))
            card.add_widget(AutoLabel(" • ".join(bits), font_size=sp(11.5), color=MUTED))
            self.showcase_grid.add_widget(card)


def _section_title(text):
    box = BoxLayout(size_hint_y=None, padding=[dp(14), dp(6), dp(14), 0])
    box.bind(minimum_height=box.setter("height"))
    box.add_widget(HLabel(text, bold=True, font_size=sp(15), color=TEXT))
    return box


class MoreScreen(BaseScreen):
    def __init__(self, root):
        super().__init__(root, "more")
        outer = BoxLayout(orientation="vertical")
        scroll = ScrollView(do_scroll_x=False, bar_width=dp(4))
        body = GridLayout(cols=1, size_hint_y=None, spacing=dp(10),
                          padding=[0, 0, 0, dp(16)])
        body.bind(minimum_height=body.setter("height"))
        body.add_widget(make_header("Plis", "Kont, modil ak senkronizasyon"))

        account = Card(pad=14, spacing=4)
        self.user_label = AutoLabel("", font_size=sp(14), bold=True)
        self.account_sub = AutoLabel("", font_size=sp(12), color=MUTED)
        account.add_widget(self.user_label)
        account.add_widget(self.account_sub)
        body.add_widget(self._wrap(account))

        menu = Card(pad=12, spacing=8)
        for label, target in (
            ("Wi-Fi Zone", "wifi"),
            ("Mennen M", "mennen"),
            ("Notifikasyon", "notifications"),
            ("Ke offline (Outbox)", "outbox"),
        ):
            menu.add_widget(FlatButton(
                label, bg=PRIMARY_SOFT, fg=PRIMARY, height=dp(42),
                font_size=sp(13.5),
                on_release=lambda *a, t=target: self.root.open_screen(t),
            ))
        menu.add_widget(FlatButton(
            "Senyalkronize kounye a", bg=PRIMARY, fg=WHITE, height=dp(42),
            font_size=sp(13.5),
            on_release=lambda *a: self.root.trigger_sync(),
        ))
        body.add_widget(self._wrap(menu))

        sync_card = Card(pad=14, spacing=4)
        sync_card.add_widget(AutoLabel("Senkronizasyon", font_size=sp(13), bold=True))
        self.sync_label = AutoLabel("", font_size=sp(12), color=MUTED)
        sync_card.add_widget(self.sync_label)
        body.add_widget(self._wrap(sync_card))

        logout_card = Card(pad=12)
        logout_card.add_widget(FlatButton(
            "Dekonekte", bg=DANGER, fg=WHITE, height=dp(42),
            font_size=sp(13.5),
            on_release=lambda *a: self.root.logout_async(),
        ))
        logout_card.add_widget(AutoLabel(
            "Dekonekte efase sesyon an, cache prive a ak aksyon ki nan ke a.",
            font_size=sp(11.5), color=MUTED,
        ))
        body.add_widget(self._wrap(logout_card))

        scroll.add_widget(body)
        outer.add_widget(scroll)
        self.add_widget(outer)

    @staticmethod
    def _wrap(widget):
        box = BoxLayout(size_hint_y=None, padding=[dp(12), 0, dp(12), 0])
        box.bind(minimum_height=box.setter("height"))
        box.add_widget(widget)
        return box

    def render_cache(self):
        st = self.engine.status()
        user = st.get("user") or {}
        if st.get("has_session"):
            label = user.get("label") or user.get("identifier") or "kont ou"
            self.user_label.text = f"Konekte kòm {label}"
            self.account_sub.text = "Sesyon an sove lokalman; modpas ou pa sere."
        else:
            self.user_label.text = "Pa konekte"
            self.account_sub.text = "Konekte pou wè done prive ou yo."
        net = "Anliy" if st.get("online") is True else (
            "Offline" if st.get("online") is False else "Ap tcheke..."
        )
        lines = [
            f"Estati: {net} • {st.get('pending', 0)} an atant • {st.get('failed', 0)} echwe",
            f"Dènye sinkronizasyon: {format_ago(st.get('last_sync'))}",
        ]
        if st.get("last_error"):
            lines.append(f"Dènye erè: {st['last_error']}")
        lines.append(f"Sèvè: {self.root.config.server_url}")
        self.sync_label.text = "\n".join(lines)


class WifiScreen(BaseScreen):
    def __init__(self, root):
        super().__init__(root, "wifi")
        layout = BoxLayout(orientation="vertical")
        layout.add_widget(make_header(
            "Wi-Fi Zone",
            "Acha ou ak kont vandè ou — done sove disponib offline",
            back="more", root=root,
        ))
        self.info = info_label()
        info_box = BoxLayout(size_hint_y=None, padding=[dp(14), dp(0), dp(14), dp(4)])
        info_box.bind(minimum_height=info_box.setter("height"))
        info_box.add_widget(self.info)
        layout.add_widget(info_box)
        self.scroll, self.grid = make_scroll()
        layout.add_widget(self.scroll)
        self.add_widget(layout)

    def render_cache(self):
        _clear(self.grid)
        purchases_snap = self.store.get_snapshot("private/wifi/purchases")
        vendor_snap = self.store.get_snapshot("private/wifi/vendor")
        if purchases_snap is None and vendor_snap is None:
            self.info.text = "Pa gen done Wi-Fi sove. Klike Sync lè ou online."
        else:
            pieces = []
            if purchases_snap:
                pieces.append(f"achte: mizajou {format_ago(purchases_snap['fetched_at'])}")
            if vendor_snap:
                pieces.append(f"vandè: mizajou {format_ago(vendor_snap['fetched_at'])}")
            self.info.text = " • ".join(pieces)

        if purchases_snap and isinstance(purchases_snap.get("payload"), dict):
            purchases = purchases_snap["payload"].get("purchases") or []
            if purchases:
                self.grid.add_widget(_section_title("Acha mwen yo"))
                for item in purchases[:30]:
                    item = item if isinstance(item, dict) else {}
                    card = Card(pad=12, spacing=3)
                    card.add_widget(AutoLabel(
                        item.get("package") or "Pake Wi-Fi",
                        font_size=sp(14), bold=True,
                    ))
                    card.add_widget(price_row(
                        fmt_money(item.get("amount_gkach")),
                        str(item.get("status") or ""),
                    ))
                    meta = []
                    if item.get("duration_minutes") is not None:
                        meta.append(f"{item.get('duration_minutes')} min")
                    if item.get("created_at"):
                        meta.append(f"achte {fmt_ts(item.get('created_at'))}")
                    if item.get("ticket_expires_at"):
                        meta.append(f"ticket jiska {fmt_ts(item.get('ticket_expires_at'))}")
                    if meta:
                        card.add_widget(AutoLabel(" • ".join(meta), font_size=sp(11.5), color=MUTED))
                    self.grid.add_widget(card)

        if vendor_snap and isinstance(vendor_snap.get("payload"), dict):
            payload = vendor_snap["payload"]
            dashboard = payload.get("dashboard") if isinstance(payload.get("dashboard"), dict) else {}
            vendor = dashboard.get("vendor") if isinstance(dashboard.get("vendor"), dict) else {}
            access = dashboard.get("access") if isinstance(dashboard.get("access"), dict) else {}
            self.grid.add_widget(_section_title("Kont vandè Wi-Fi"))
            vcard = Card(pad=12, spacing=3)
            vcard.add_widget(AutoLabel(
                vendor.get("business_name") or "Kont vandè",
                font_size=sp(14), bold=True,
            ))
            bits = []
            if vendor.get("status"):
                bits.append(f"estati: {vendor['status']}")
            if access.get("state"):
                bits.append(f"akses: {access['state']}")
            if bits:
                vcard.add_widget(AutoLabel(" • ".join(bits), font_size=sp(12), color=MUTED))
            packages = payload.get("packages") or []
            vcard.add_widget(AutoLabel(
                f"{len(packages)} pake konfigire", font_size=sp(12), color=MUTED,
            ))
            for pkg in packages[:20]:
                pkg = pkg if isinstance(pkg, dict) else {}
                line = BoxLayout(orientation="horizontal", size_hint_y=None,
                                 height=dp(26), spacing=dp(8))
                line.add_widget(HLabel(str(pkg.get("name") or "Pake"), size=12.5))
                detail = fmt_money(pkg.get("price_gkach"))
                if pkg.get("duration_minutes") is not None:
                    detail += f" • {pkg['duration_minutes']} min"
                line.add_widget(HLabel(detail, size=11.5, color=MUTED, halign="right"))
                vcard.add_widget(line)
            self.grid.add_widget(vcard)

        note = Card(pad=14)
        note.add_widget(AutoLabel(
            "Achte pake, renouvle abònman, jenere vouchers ak transfè Gkach "
            "mande entènèt — yo pa janm mete nan ke offline.",
            font_size=sp(12.5), color=MUTED,
        ))
        self.grid.add_widget(note)


class MennenScreen(BaseScreen):
    def __init__(self, root):
        super().__init__(root, "mennen")
        layout = BoxLayout(orientation="vertical")
        layout.add_widget(make_header(
            "Mennen M",
            "Vwayaj ou yo — lis la disponib offline",
            back="more", root=root,
        ))
        self.info = info_label()
        info_box = BoxLayout(size_hint_y=None, padding=[dp(14), dp(0), dp(14), dp(4)])
        info_box.bind(minimum_height=info_box.setter("height"))
        info_box.add_widget(self.info)
        layout.add_widget(info_box)
        self.scroll, self.grid = make_scroll()
        layout.add_widget(self.scroll)
        self.add_widget(layout)

    def render_cache(self):
        _clear(self.grid)
        snap = self.store.get_snapshot("private/mennen/trips")
        note = Card(pad=14)
        note.add_widget(AutoLabel(
            "Chèche chofè, rezèvasyon, negosyasyon, aksepte, peman ak "
            "konplete vwayaj mande entènèt.",
            font_size=sp(12.5), color=MUTED,
        ))
        if snap is None:
            self.info.text = "Pa gen done vwayaj sove. Klike Sync lè ou online."
            self.grid.add_widget(message_card(
                "Lis vwayaj ou yo ap parèt isit la apre senkronizasyon an."
            ))
            self.grid.add_widget(note)
            return
        payload = snap["payload"] if isinstance(snap.get("payload"), dict) else {}
        trips = payload.get("trips") or []
        self.info.text = (
            f"{len(trips)} vwayaj • mizajou {format_ago(snap['fetched_at'])}"
        )
        if not trips:
            self.grid.add_widget(message_card("Ou pa gen okenn vwayaj pou kounye a."))
        for trip in trips[:40]:
            trip = trip if isinstance(trip, dict) else {}
            card = Card(pad=12, spacing=3)
            card.add_widget(AutoLabel(
                trip.get("route") or f"Vwayaj #{trip.get('trip_id', '')}",
                font_size=sp(14), bold=True,
            ))
            card.add_widget(price_row(
                trip.get("price") or "",
                str(trip.get("status") or ""),
            ))
            if trip.get("meta"):
                card.add_widget(AutoLabel(trip["meta"], font_size=sp(11.5), color=MUTED))
            self.grid.add_widget(card)
        self.grid.add_widget(note)


class NotificationsScreen(BaseScreen):
    def __init__(self, root):
        super().__init__(root, "notifications")
        layout = BoxLayout(orientation="vertical")
        layout.add_widget(make_header(
            "Notifikasyon",
            "Li mesaj ou yo — make kòm li ka tann entènèt",
            back="more", root=root,
        ))
        self.info = info_label()
        info_box = BoxLayout(size_hint_y=None, padding=[dp(14), dp(0), dp(14), dp(4)])
        info_box.bind(minimum_height=info_box.setter("height"))
        info_box.add_widget(self.info)
        layout.add_widget(info_box)
        self.scroll, self.grid = make_scroll()
        layout.add_widget(self.scroll)
        self.add_widget(layout)

    def _mark_read(self, notif_id):
        self.root.mark_notification_read(notif_id)

    def render_cache(self):
        _clear(self.grid)
        snap = self.store.get_snapshot("private/notifications")
        if snap is None:
            self.info.text = "Pa gen notifikasyon ki sove. Klike Sync lè ou online."
            self.grid.add_widget(message_card(
                "Notifikasyon ou yo ap parèt isit la apre senkronizasyon an."
            ))
            return
        payload = snap["payload"] if isinstance(snap.get("payload"), dict) else {}
        items = payload.get("items") or []
        unread = payload.get("unread_count", 0) or 0
        self.info.text = (
            f"{unread} pa li • {len(items)} afichaj • "
            f"mizajou {format_ago(snap['fetched_at'])}"
        )
        if not items:
            self.grid.add_widget(message_card("Pa gen notifikasyon pou kounye a."))
            return
        for item in items[:30]:
            item = item if isinstance(item, dict) else {}
            is_read = bool(item.get("is_read"))
            card = Card(pad=12, spacing=3)
            card.add_widget(AutoLabel(
                item.get("title") or "Notifikasyon",
                font_size=sp(14), bold=not is_read,
            ))
            if item.get("message"):
                card.add_widget(AutoLabel(
                    item.get("message"), font_size=sp(12.5), color=MUTED,
                ))
            bits = []
            if item.get("category_label"):
                bits.append(str(item["category_label"]))
            if item.get("time_ago"):
                bits.append(str(item["time_ago"]))
            bits.append("LI" if is_read else "PA LI")
            card.add_widget(AutoLabel(" • ".join(bits), font_size=sp(11), color=
                                      MUTED if is_read else PRIMARY))
            if not is_read and item.get("id") is not None:
                card.add_widget(FlatButton(
                    "Make kòm li",
                    bg=PRIMARY_SOFT,
                    fg=PRIMARY,
                    height=dp(36),
                    font_size=sp(12.5),
                    on_release=lambda *a, nid=item.get("id"): self._mark_read(nid),
                ))
            self.grid.add_widget(card)


class OutboxScreen(BaseScreen):
    def __init__(self, root):
        super().__init__(root, "outbox")
        layout = BoxLayout(orientation="vertical")
        layout.add_widget(make_header(
            "Ke offline",
            "Aksyon ou fè san entènèt — y ap voye lè koneksyon retounen",
            back="more", root=root,
        ))
        self.info = info_label()
        info_box = BoxLayout(size_hint_y=None, padding=[dp(14), dp(0), dp(14), dp(4)])
        info_box.bind(minimum_height=info_box.setter("height"))
        info_box.add_widget(self.info)
        layout.add_widget(info_box)
        self.scroll, self.grid = make_scroll()
        layout.add_widget(self.scroll)
        self.add_widget(layout)

    def render_cache(self):
        _clear(self.grid)
        counts = self.store.outbox_counts()
        st = self.engine.status()
        self.info.text = (
            f"{counts.get('pending', 0)} an atant • {counts.get('failed', 0)} echwe • "
            f"{'anliy' if st.get('online') is True else 'offline'}"
        )
        items = self.store.list_outbox()
        if not items:
            self.grid.add_widget(message_card(
                "Ke a vid. Aksyon ki ka tann (panier, make notifikasyon li, like) "
                "ap parèt isit la si ou offline."
            ))
        status_text = {
            "pending": "An atant",
            "failed": "Echwe",
            "sending": "Ap voye",
        }
        for item in items:
            status = item.get("status") or "pending"
            card = Card(pad=12, spacing=3)
            title = item.get("description") or f"{item.get('method')} {item.get('path')}"
            card.add_widget(AutoLabel(title, font_size=sp(13.5), bold=True))
            card.add_widget(AutoLabel(
                f"{item.get('method')} {item.get('path')} • "
                f"{format_ago(item.get('created_at'))}",
                font_size=sp(11), color=MUTED,
            ))
            status_label = status_text.get(status, status)
            if item.get("attempts"):
                status_label += f" • eseye {item['attempts']}x"
            card.add_widget(AutoLabel(
                status_label, font_size=sp(12), bold=True,
                color=DANGER if status == "failed" else PRIMARY,
            ))
            if item.get("last_error"):
                card.add_widget(AutoLabel(
                    item["last_error"], font_size=sp(11.5), color=DANGER,
                ))
            row = BoxLayout(orientation="horizontal", size_hint_y=None,
                            height=dp(38), spacing=dp(8))
            if status == "failed":
                row.add_widget(FlatButton(
                    "Re-eseye", bg=PRIMARY_SOFT, fg=PRIMARY, height=dp(36),
                    font_size=sp(12.5),
                    on_release=lambda *a, iid=item.get("id"): self.root.retry_outbox(iid),
                ))
            row.add_widget(FlatButton(
                "Efase", bg=LINE, fg=TEXT, height=dp(36), font_size=sp(12.5),
                on_release=lambda *a, iid=item.get("id"): self.root.discard_outbox(iid),
            ))
            card.add_widget(row)
            self.grid.add_widget(card)

        log = self.store.list_sync_log(limit=12)
        if log:
            self.grid.add_widget(_section_title("Istwa senkronizasyon"))
            for entry in log:
                text = f"{format_ago(entry.get('at'))} • {entry.get('method') or ''} {entry.get('path') or ''} • {entry.get('status')}"
                if entry.get("message"):
                    text += f" ({entry['message']})"
                card = Card(pad=8)
                card.add_widget(AutoLabel(text, font_size=sp(11), color=MUTED))
                self.grid.add_widget(card)


# --------------------------------------------------------------------- root
class Root(BoxLayout):
    def __init__(self, app, **kwargs):
        super().__init__(orientation="vertical", **kwargs)
        self.app = app
        self.config = app.config
        self.store = app.store
        self.client = app.client
        self.engine = app.engine
        self._seen_version = -1
        self._mache_loading = set()
        self._sync_thread = None
        self._last_status = {}
        self._stopped = False

        with self.canvas.before:
            self._bg_color = Color(*BG)
            self._bg_rect = Rectangle(pos=self.pos, size=self.size)
        self.bind(pos=self._sync_bg, size=self._sync_bg)

        self.topbar = TopBar(self)
        self.toast = ToastBar()
        self.sm = ScreenManager(transition=NoTransition())
        self.nav = BottomNav(self)

        self.add_widget(self.topbar)
        self.add_widget(self.toast)
        self.add_widget(self.sm)
        self.add_widget(self.nav)

        for screen in (
            LoginScreen(self),
            FeedScreen(self),
            MacheScreen(self),
            WalletScreen(self),
            KonferansScreen(self),
            MoreScreen(self),
            WifiScreen(self),
            MennenScreen(self),
            NotificationsScreen(self),
            OutboxScreen(self),
        ):
            self.sm.add_widget(screen)

        self.sm.bind(current=self._on_screen_changed)
        initial = "feed" if self.client.has_local_session() else "login"
        self.sm.current = initial
        self._on_screen_changed(self.sm, initial)
        self.update_status(self.engine.status())

    def _sync_bg(self, *args):
        self._bg_rect.pos = self.pos
        self._bg_rect.size = self.size

    # ------------------------------------------------------------- ui utils
    def show_toast(self, message, error=False):
        self.toast.show(message, error=error)

    def on_task_error(self, error):
        if isinstance(error, AuthRequired):
            self.open_screen("login")
            self.show_toast("Sesyon an ekspire. Konekte ankò.", error=True)
        else:
            self.show_toast(str(error) or error.__class__.__name__, error=True)

    def run_async(self, fn, on_done=None):
        """Run blocking work off the UI thread; callbacks run on the UI thread."""
        def worker():
            result = None
            error = None
            try:
                result = fn()
            except Exception as exc:  # noqa: BLE001 - surfaced to the UI
                error = exc

            def finish(dt):
                try:
                    if on_done is not None:
                        on_done(result, error)
                finally:
                    self.poll(0)

            Clock.schedule_once(finish, 0)

        threading.Thread(target=worker, name="g2y-task", daemon=True).start()

    # ---------------------------------------------------------- navigation
    def open_screen(self, name):
        if self.sm.has_screen(name) and self.sm.current != name:
            self.sm.current = name
        elif self.sm.has_screen(name):
            self.refresh_current_screen()

    def switch_tab(self, name):
        self.open_screen(name)

    def _on_screen_changed(self, _sm, name):
        is_login = (name == "login")
        self.topbar.height = 0 if is_login else dp(58)
        self.topbar.opacity = 0 if is_login else 1
        self.nav.height = 0 if is_login else dp(58)
        self.nav.opacity = 0 if is_login else 1
        self.nav.set_active(name)
        self.refresh_current_screen()

    def refresh_current_screen(self):
        screen = self.sm.current_screen
        if screen is not None and hasattr(screen, "render_cache"):
            try:
                screen.render_cache()
            except Exception as exc:  # noqa: BLE001 - keep UI alive
                self.show_toast(f"Erè afichaj: {exc}", error=True)

    def update_status(self, st):
        self._last_status = st
        if st.get("syncing"):
            text, color = "Ap senkronize...", WHITE
        elif st.get("online") is True:
            text, color = "Anliy", ONLINE_FG
        elif st.get("online") is False:
            text, color = "Offline", OFFLINE_FG
        else:
            text, color = "Ap tcheke...", WHITE
        pending = int(st.get("pending", 0) or 0) + int(st.get("failed", 0) or 0)
        if pending:
            text = f"{text} • {pending}"
        self.topbar.status_label.text = text
        self.topbar.status_label.color = color

    def poll(self, dt=0):
        if self._stopped:
            return
        try:
            st = self.engine.status()
        except Exception:
            # The store may already be closing during app shutdown; a late
            # worker callback must never crash the UI loop.
            return
        self.update_status(st)
        if st.get("data_version") != self._seen_version:
            self._seen_version = st.get("data_version")
            self.refresh_current_screen()
        if (
            st.get("needs_login")
            and not st.get("has_session")
            and self.sm.current != "login"
        ):
            self.sm.current = "login"
            self.show_toast("Sesyon an ekspire. Konekte ankò.", error=True)

    # -------------------------------------------------------------- actions
    def on_logged_in(self, user):
        self.engine.notify_logged_in()
        label = (user or {}).get("label") or (user or {}).get("identifier") or ""
        self.show_toast(f"Byenveni, {label}!" if label else "Ou konekte.")
        self.open_screen("feed")
        self.trigger_sync(silent=True)

    def logout_async(self):
        def work():
            return self.client.logout()

        def done(result, error):
            if error is not None:
                self.on_task_error(error)
                return
            self.engine.notify_logged_in()
            self.show_toast("Ou dekonekte.")
            self.sm.current = "login"

        self.run_async(work, done)

    def trigger_sync(self, silent=False):
        """Manual or post-login sync in a background thread."""
        if self._sync_thread is not None and self._sync_thread.is_alive():
            if not silent:
                self.show_toast("Senkronizasyon deja ap mache.")
            return

        def work():
            return self.engine.sync_now(probe=True)

        def done(result, error):
            if error is not None:
                self.on_task_error(error)
                return
            if result.get("busy"):
                if not silent:
                    self.show_toast("Senkronizasyon deja ap mache.")
                return
            if not result.get("online"):
                if not silent:
                    self.show_toast(
                        "Toujou offline. Done sove yo rete disponib.", error=True,
                    )
                return
            if result.get("needs_login"):
                self.show_toast("Konekte ankò pou senkronize done prive yo.", error=True)
                return
            processed = int(result.get("processed", 0) or 0)
            failed = int(result.get("failed", 0) or 0)
            if processed or failed:
                msg = f"Senkronize • {processed} aksyon voye"
                if failed:
                    msg += f" • {failed} echwe"
                self.show_toast(msg, error=False)
            elif not silent:
                self.show_toast("Done ajou.")

        def runner():
            try:
                result = work()
            except Exception as exc:  # noqa: BLE001
                result = None
                error = exc
            else:
                error = None

            def finish(dt):
                try:
                    done(result, error)
                finally:
                    self.poll(0)

            Clock.schedule_once(finish, 0)

        self._sync_thread = threading.Thread(
            target=runner, name="g2y-sync-manual", daemon=True,
        )
        self._sync_thread.start()
        if not silent:
            self.show_toast("Ap senkronize...")

    def load_mache(self, category, sort, on_done=None):
        key = f"public/mache/{category}/{sort}"
        if key in self._mache_loading:
            return
        self._mache_loading.add(key)
        params = {
            "page": 1,
            "per_page": min(40, self.config.page_size * 2),
            "category": category,
            "sort": sort,
        }

        def work():
            return self.client.get_json(
                "/mache/api/products",
                params=params,
                cache_key=key,
                kind="mache",
            )

        def done(result, error):
            self._mache_loading.discard(key)
            if on_done is not None:
                on_done()
            if error is not None:
                self.on_task_error(error)

        self.run_async(work, done)

    def add_to_cart(self, ad_id, quantity=1, label=""):
        def work():
            return self.client.mutate(
                "POST",
                f"/cart/add/{ad_id}",
                body={"quantity": int(quantity)},
                body_kind="form",
                description=f"Ajoute nan panier: {label or ad_id}",
            )

        def done(result, error):
            if error is not None:
                self.on_task_error(error)
                return
            if result.get("queued"):
                self.show_toast(
                    f"Sove offline — ap voye lè entènèt retounen "
                    f"({result.get('pending', 0)} an atan)."
                )
                return
            self.show_toast("Ajoute nan panier.")
            self.trigger_private_refresh(("cart_count",))

        self.run_async(work, done)

    def mark_notification_read(self, notif_id):
        def work():
            return self.client.mutate(
                "POST",
                f"/api/notifications/{int(notif_id)}/read",
                body=None,
                body_kind="none",
                description=f"Make notifikasyon #{notif_id} kòm li",
            )

        def done(result, error):
            if error is not None:
                self.on_task_error(error)
                return
            if result.get("queued"):
                self.show_toast("Ap make li lè ou online.")
                return
            self.show_toast("Notifikasyon make kòm li.")
            self.trigger_private_refresh(("notifications",))

        self.run_async(work, done)

    def trigger_private_refresh(self, only):
        """Refresh specific private snapshots without a full sync/probe."""
        if not self.client.has_local_session():
            return

        def work():
            return self.engine.refresh_private(only=tuple(only))

        def done(result, error):
            if error is not None:
                self.on_task_error(error)

        self.run_async(work, done)

    def retry_outbox(self, item_id):
        if item_id is None:
            return
        if self.store.retry_failed(item_id):
            self.show_toast("Ap eseye voye ankò...")
            self.trigger_sync(silent=True)
        self.poll(0)

    def discard_outbox(self, item_id):
        if item_id is None:
            return
        if self.store.discard_item(item_id):
            self.show_toast("Aksyon an efase.")
        self.poll(0)


# ---------------------------------------------------------------------- app
class G2YNativeApp(App):
    title = "Glory2Yah"
    name = "glory2yah"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.stop_event = threading.Event()
        self.worker = None
        self.root_widget = None
        self._poll_event = None

    def build(self):
        data_dir = os.environ.get("G2Y_NATIVE_DATA_DIR")
        if not data_dir and sys.platform == "android":
            data_dir = self.user_data_dir
        self.config = load_config(data_dir=data_dir)
        self.store = LocalStore(self.config.db_path)
        self.client = G2YClient(self.config, self.store)
        self.engine = SyncEngine(self.client, self.store, self.config)
        self.root_widget = Root(self)

        if "G2Y_NATIVE_HEADLESS" not in os.environ:
            try:
                if sys.platform not in ("android", "ios"):
                    Window.size = (430, 820)
                Window.softinput_mode = "below_target"
            except Exception:
                pass
        self._poll_event = Clock.schedule_interval(self.root_widget.poll, 0.6)
        return self.root_widget

    def on_start(self):
        if "G2Y_NATIVE_HEADLESS" in os.environ:
            return
        self.worker = threading.Thread(
            target=self._worker_loop, name="g2y-sync-loop", daemon=True,
        )
        self.worker.start()

    def _worker_loop(self):
        while not self.stop_event.is_set():
            try:
                self.engine.tick()
            except Exception:
                pass
            self.stop_event.wait(max(0.2, self.config.probe_interval))

    def on_resume(self):
        if "G2Y_NATIVE_HEADLESS" in os.environ:
            return
        threading.Thread(
            target=self._safe_tick, name="g2y-resume-tick", daemon=True,
        ).start()

    def _safe_tick(self):
        try:
            self.engine.tick()
        except Exception:
            pass

    def on_stop(self):
        self.stop_event.set()
        if self.root_widget is not None:
            self.root_widget._stopped = True
        if self._poll_event is not None:
            try:
                self._poll_event.cancel()
            except Exception:
                pass
            self._poll_event = None
        try:
            self.client.close()
        finally:
            self.store.close()


def run_app():
    G2YNativeApp().run()


if __name__ == "__main__":
    run_app()
