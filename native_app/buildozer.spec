[app]
# Kivy native client for the Glory2Yah Flask server (hybrid offline-first app).
title = Glory2Yah
package.name = glory2yah
package.domain = net.glory2yah

source.dir = .
source.include_exts = py,png,jpg,kv,atlas,ttf
# Keep test/docs/build artefacts out of the APK.
source.exclude_dirs = tests,.pytest_cache,__pycache__,bin
source.exclude_patterns = *.pyc,*.md

version = 1.0.0

# Kivy core only: no KivyMD (avoids version coupling), plus requests/certifi
# for HTTPS calls to the Flask backend.
requirements = python3,kivy==2.3.1,requests,certifi

orientation = portrait
fullscreen = 0
# Android 7.0+ (Kivy 2.3 supports API 21+, modern Play requires newer targets).
android.api = 33
android.minapi = 24
android.ndk_api = 24
android.archs = arm64-v8a, armeabi-v7a
android.accept_sdk_license = True
android.permissions = INTERNET,ACCESS_NETWORK_STATE

# The native app talks to the public Flask server over HTTPS; the default URL
# is https://www.glory2yah.net. A self-hosted build can override it with the
# G2Y_NATIVE_SERVER_URL environment variable (or G2Y_SERVER_URL) before launch.

# Offline-first: the app must open and work with no network. No background
# services, no push, no Google Play services are required.
services =
android.logcat_filters = *:S python:D

[buildozer]
log_level = 2
warn_on_root = 1
