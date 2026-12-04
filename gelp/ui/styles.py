"""Simple Material-like UI style helpers for the app.
This file defines color constants and helper functions to apply a consistent
appearance (buttons, labels, logs) across the Tkinter app.
"""

import tkinter as tk
from tkinter import font, ttk

# Material-like palette (modern, green accent to match existing highlights)
PRIMARY = "#ffffff"            # main background (panels)
WINDOW_BG = "#f6f7fb"         # window background
SURFACE = "#ffffff"            # card surface
ACCENT = "#4caf50"             # primary accent (green)
ACCENT_DARK = "#388e3c"
ACCENT_BLUE = "#2196f3"         # tab active color (blue)
TEXT = "#222222"
SUBTEXT = "#6b7280"
BORDER = "#d1d5db"

FONT_FAMILY = "Segoe UI"
BASE_FONT = (FONT_FAMILY, 13)
TITLE_FONT = (FONT_FAMILY, 15, "bold")
MONO_FONT = ("Consolas", 12)


def apply_style(root: tk.Tk):
    """Apply global style to the root and configure ttk styles."""
    style = ttk.Style(root)
    for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
        font.nametofont(name, root=root).configure(size=13)
    root.option_add("*TCombobox*Listbox.font", "TkTextFont")

    # Use default theme and tweak style elements
    try:
        style.theme_use("clam")
    except Exception:
        pass

    # Window bg
    root.configure(bg=WINDOW_BG)

    # TTK frame / labelframe styles
    style.configure("Card.TFrame", background=SURFACE)
    style.configure("Card.TLabelframe", background=SURFACE, bordercolor=BORDER)

    # Button style (ttk)
    style.configure(
        "Accent.TButton",
        background=ACCENT,
        foreground="white",
        relief="flat",
        padding=6,
        font=BASE_FONT,
    )
    style.map("Accent.TButton", background=[("active", ACCENT_DARK)])

    # Secondary button
    style.configure("Ghost.TButton", background=WINDOW_BG, foreground=TEXT, padding=6, font=BASE_FONT)

    # Logs Text style can't be set via ttk, but we can use the constants elsewhere


def button_config(variant: str = "primary") -> dict:
    """Return kwarg dict for a tk.Button based on variant.
    """
    if variant == "primary":
        return {
            "bg": ACCENT,
            "activebackground": ACCENT_DARK,
            "fg": "white",
            "relief": "flat",
            "borderwidth": 0,
            "padx": 12,
            "pady": 5,
        }
    elif variant == "ghost":
        return {
            "bg": WINDOW_BG,
            "activebackground": "#e9eef2",
            "fg": TEXT,
            "relief": "flat",
            "borderwidth": 0,
            "padx": 10,
            "pady": 5,
        }
    elif variant == "danger":
        return {
            "bg": "#ff6b6b",
            "activebackground": "#ff5252",
            "fg": "white",
            "relief": "flat",
            "borderwidth": 0,
            "padx": 12,
            "pady": 5,
        }
    else:
        return {}


def style_logs(text_widget: tk.Text):
    """Apply consistent visual style to the Logs Text widget."""
    text_widget.configure(bg=SURFACE, fg=TEXT, font=MONO_FONT, bd=1, relief="solid", highlightthickness=0)
    # remove default margins/padding
    text_widget.configure(spacing1=2, spacing3=2)


def entry_config() -> dict:
    """Return kwargs for a styled tk.Entry widget."""
    return {"bg": SURFACE, "fg": TEXT, "font": BASE_FONT, "bd": 1, "relief": "solid", "insertbackground": TEXT, "highlightthickness": 0}


def spinbox_config() -> dict:
    """Return kwargs for a styled tk.Spinbox widget."""
    return {"bg": SURFACE, "fg": TEXT, "font": BASE_FONT, "bd": 1, "relief": "solid", "highlightthickness": 0, "width": 8}


def label_config(variant: str = "regular") -> dict:
    if variant == "title":
        return {"bg": SURFACE, "fg": TEXT, "font": TITLE_FONT}
    elif variant == "underline":
        return {"bg": SURFACE, "fg": TEXT, "font": (*BASE_FONT, "underline")}
    else:
        return {"bg": SURFACE, "fg": SUBTEXT, "font": BASE_FONT}


def style_button(widget: tk.Button, variant: str = "primary"):
    """Style a tk.Button in-place according to a variant."""
    cfg = button_config(variant)
    widget.configure(
        bg=cfg.get("bg"),
        activebackground=cfg.get("activebackground"),
        fg=cfg.get("fg"),
        relief=cfg.get("relief"),
        borderwidth=cfg.get("borderwidth"),
        padx=cfg.get("padx"),
        pady=cfg.get("pady"),
        font=BASE_FONT,
    )


def style_entry(widget: tk.Widget):
    widget.configure(bg=SURFACE, fg=TEXT, font=BASE_FONT, bd=1, relief="solid", insertbackground=TEXT)


# Export constants and helpers for convenience
__all__ = [
    "apply_style",
    "button_config",
    "style_button",
    "style_logs",
    "entry_config",
    "spinbox_config",
    "label_config",
    "style_entry",
    "WINDOW_BG",
    "SURFACE",
    "ACCENT",
    "ACCENT_BLUE",
    "BORDER",
    "BASE_FONT",
    "TITLE_FONT",
]
