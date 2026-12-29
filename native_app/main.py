#!/usr/bin/env python3
"""Entry point for the Glory2Yah native Kivy application.

Run from the repository root:
    python native_app/main.py

Android packaging (Buildozer) uses this same file as ``main.py``.
"""
import os
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# Kivy on Windows is most reliable with the bundled ANGLE (OpenGL ES 2)
# backend; the default desktop OpenGL context can stall on some drivers.
if sys.platform.startswith("win") and "KIVY_GL_BACKEND" not in os.environ:
    os.environ["KIVY_GL_BACKEND"] = "angle_sdl2"

from g2y_native.ui import run_app  # noqa: E402

if __name__ == "__main__":
    run_app()
