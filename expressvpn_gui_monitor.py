#!/usr/bin/env python3
"""
Monitor the ExpressVPN Windows GUI and record connected servers.

This script does not use the ExpressVPN API. It reads visible UI text from the
desktop window and infers connection status + server name.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

try:
    from pywinauto import Desktop, mouse
    from pywinauto.keyboard import send_keys
except Exception as exc:  # pragma: no cover
    print("Failed to import pywinauto. Install dependencies first.")
    print(f"Import error: {exc}")
    sys.exit(1)


BLOCKED_LOCATION_WORDS = {
    "expressvpn",
    "connected",
    "not connected",
    "not",
    "disconnect",
    "connect",
    "smart location",
    "selected location",
    "location",
    "protocol",
    "settings",
    "preferences",
    "help",
    "sign out",
    "logout",
    "options",
    "menu",
    "account",
    "diagnostics",
    "vpn is on",
    "vpn is off",
}

LOCATION_LABELS = {
    "location",
    "selected location",
    "smart location",
    "current location",
}

ALL_REGIONS = (
    "Asia Pacific",
    "Americas",
    "Europe",
    "Middle East and Africa",
)


@dataclass
class Snapshot:
    found_window: bool
    connected: Optional[bool]
    server: Optional[str]
    raw_texts: list[str]


@dataclass
class ConnectionEvent:
    timestamp: str
    status: str
    server: str


@dataclass
class QuickConnectOption:
    server: str
    label: str
    control: object


class ExpressVpnGuiReader:
    def __init__(self, window_title_regex: str) -> None:
        self.window_title_regex = window_title_regex
        self.desktop_uia = Desktop(backend="uia")
        self.desktop_win32 = Desktop(backend="win32")

    def read_snapshot(self) -> Snapshot:
        window = self._find_window()
        if window is None:
            return Snapshot(
                found_window=False,
                connected=None,
                server=None,
                raw_texts=[],
            )

        texts = self._collect_texts(window)
        connected = self._extract_connected_state(texts)
        server = self._extract_server_name(texts)
        return Snapshot(
            found_window=True,
            connected=connected,
            server=server,
            raw_texts=texts,
        )

    def get_window(self):
        return self._find_window()

    def focus_window(self, window) -> None:
        for method_name in ("restore", "set_focus", "set_keyboard_focus"):
            method = getattr(window, method_name, None)
            if callable(method):
                try:
                    method()
                except Exception:
                    pass

    def list_quick_connect_options(self, window) -> list[QuickConnectOption]:
        controls = self._all_controls(window)
        options: list[QuickConnectOption] = []
        seen_servers: set[str] = set()

        for ctrl in controls:
            for text in self._extract_text_candidates(ctrl):
                normalized = self._normalize_spaces(text)
                server = self._extract_server_from_action_text(normalized)
                if not server:
                    continue

                key = server.lower()
                if key in seen_servers:
                    continue
                seen_servers.add(key)
                options.append(QuickConnectOption(server=server, label=normalized, control=ctrl))
                break

        return options

    def find_disconnect_control(self, window) -> tuple[Optional[object], Optional[str]]:
        return self._find_control_by_patterns(
            window,
            patterns=(
                r"\bdisconnect\b",
                r"\bvpn is on\b",
            ),
        )

    def find_abort_connection_control(self, window) -> tuple[Optional[object], Optional[str]]:
        return self._find_control_by_patterns(
            window,
            patterns=(
                r"\bdisconnect\b",
                r"\bcancel\b",
                r"\bstop\b",
                r"\babort\b",
            ),
        )

    def find_choose_location_control(self, window) -> tuple[Optional[object], Optional[str]]:
        return self._find_control_by_patterns(
            window,
            patterns=(
                r"\bchoose another location\b",
                r"\bchange location\b",
                r"\bselect location\b",
            ),
        )

    def find_back_to_main_list_control(self, window) -> tuple[Optional[object], Optional[str]]:
        return self._find_control_by_patterns(
            window,
            patterns=(
                r"\bback to main list\b",
                r"\bback\b",
            ),
        )

    def find_search_control(self, window) -> tuple[Optional[object], Optional[str]]:
        return self._find_control_by_patterns(
            window,
            patterns=(
                r"^search for a city or country$",
                r"^search$",
            ),
        )

    def find_connect_control(self, window, target_server: Optional[str] = None) -> tuple[Optional[object], Optional[str]]:
        if target_server:
            target = re.escape(target_server)
            ctrl, label = self._find_control_by_patterns(
                window,
                patterns=(
                    rf"^connect to\s*{target}$",
                    rf"\bconnect to\s*{target}\b",
                ),
            )
            if ctrl is not None:
                return ctrl, label

        return self._find_control_by_patterns(
            window,
            patterns=(
                r"^connect to\b",
            ),
        )

    def find_tree_item_control(self, window, item_name: str) -> tuple[Optional[object], Optional[str]]:
        target = self._normalize_spaces(item_name).lower()
        for ctrl in self._all_controls(window):
            try:
                ctype = ctrl.element_info.control_type
            except Exception:
                ctype = ""
            if ctype != "TreeItem":
                continue

            for text in self._extract_text_candidates(ctrl):
                normalized = self._normalize_spaces(text)
                if normalized.lower() == target:
                    return ctrl, normalized
        return None, None

    def list_tree_item_labels(self, window) -> list[str]:
        labels: list[str] = []
        for ctrl in self._all_controls(window):
            try:
                ctype = ctrl.element_info.control_type
            except Exception:
                ctype = ""
            if ctype != "TreeItem":
                continue

            for text in self._extract_text_candidates(ctrl):
                normalized = self._normalize_spaces(text)
                if normalized:
                    labels.append(normalized)
                    break

        deduped = list(dict.fromkeys(labels))
        return deduped

    def find_location_result_control(self, window, target_server: str) -> tuple[Optional[object], Optional[str]]:
        target_key = location_key(target_server)
        for ctrl in self._all_controls(window):
            for text in self._extract_text_candidates(ctrl):
                normalized = self._normalize_spaces(text)
                if not normalized:
                    continue

                extracted = self._extract_server_from_action_text(normalized)
                if extracted and location_key(extracted) == target_key:
                    return ctrl, normalized

                if location_key(normalized) == target_key:
                    return ctrl, normalized

        return None, None

    def _find_control_by_patterns(self, window, patterns: tuple[str, ...]) -> tuple[Optional[object], Optional[str]]:
        compiled = [re.compile(p, flags=re.IGNORECASE) for p in patterns]
        for ctrl in self._all_controls(window):
            for text in self._extract_text_candidates(ctrl):
                normalized = self._normalize_spaces(text)
                if any(rx.search(normalized) for rx in compiled):
                    return ctrl, normalized
        return None, None

    def _all_controls(self, window) -> list[object]:
        controls = [window]
        try:
            controls.extend(window.descendants())
        except Exception:
            pass
        return controls

    def _find_window(self):
        candidates = []

        for desktop in (self.desktop_uia, self.desktop_win32):
            try:
                windows = desktop.windows(title_re=self.window_title_regex, visible_only=True)
                candidates.extend(windows)
            except Exception:
                continue

        if not candidates:
            return None

        ranked = sorted(candidates, key=self._window_rank, reverse=True)
        best = ranked[0]
        if self._window_rank(best) < 0:
            return None
        return best

    def _window_rank(self, wrapper) -> float:
        title = ""
        try:
            title = self._normalize_spaces(wrapper.window_text() or "")
        except Exception:
            title = ""
        lower_title = title.lower()

        score = 0.0
        if re.search(r"\bexpressvpn\b", lower_title):
            score += 200.0
        if lower_title.strip() == "expressvpn":
            score += 200.0
        if lower_title.startswith("expressvpn"):
            score += 60.0

        # Strongly avoid common developer windows if a broad regex is used.
        noisy_tokens = (
            "visual studio code",
            "windows terminal",
            "powershell",
            "cmd.exe",
            ".py",
            ".md",
            ".json",
            ".txt",
            "github",
            "slack",
            "chrome",
            "firefox",
            "edge",
        )
        if any(token in lower_title for token in noisy_tokens):
            score -= 300.0

        def area(wrapper) -> int:
            try:
                rect = wrapper.rectangle()
                return max(0, (rect.right - rect.left) * (rect.bottom - rect.top))
            except Exception:
                return 0

        score += float(area(wrapper)) / 1_000_000.0
        return score

    def _collect_texts(self, window) -> list[str]:
        # Read text from whichever backend found the window.
        # Then also try the same native window handle in the other backend.
        values: list[str] = []
        seen_handles: set[int] = set()

        self._collect_texts_from_wrapper(window, values)
        handle = getattr(window, "handle", None)
        if isinstance(handle, int):
            seen_handles.add(handle)
        else:
            handle = None

        if handle is not None:
            for desktop in (self.desktop_uia, self.desktop_win32):
                try:
                    other = desktop.window(handle=handle)
                    other_handle = getattr(other, "handle", None)
                    if isinstance(other_handle, int) and other_handle in seen_handles:
                        continue
                    self._collect_texts_from_wrapper(other, values)
                    if isinstance(other_handle, int):
                        seen_handles.add(other_handle)
                except Exception:
                    continue

        deduped = list(dict.fromkeys(values))
        return [self._normalize_spaces(v) for v in deduped if v]

    def _collect_texts_from_wrapper(self, window, values: list[str]) -> None:
        for text in self._extract_text_candidates(window):
            if text:
                values.append(text)

        try:
            descendants = window.descendants()
        except Exception:
            descendants = []

        for ctrl in descendants:
            for text in self._extract_text_candidates(ctrl):
                if text:
                    values.append(text)

    def _extract_text_candidates(self, ctrl) -> list[str]:
        candidates: list[str] = []

        try:
            raw = (ctrl.window_text() or "").strip()
            if raw:
                candidates.append(raw)
        except Exception:
            pass

        try:
            name = (ctrl.element_info.name or "").strip()
            if name:
                candidates.append(name)
        except Exception:
            pass

        # Legacy values can expose text that Name/window_text don't.
        try:
            legacy = ctrl.legacy_properties()
            if isinstance(legacy, dict):
                for key in ("Name", "Value", "Description", "Help"):
                    value = legacy.get(key)
                    if isinstance(value, str) and value.strip():
                        candidates.append(value.strip())
        except Exception:
            pass

        return candidates

    @staticmethod
    def _normalize_spaces(value: str) -> str:
        return re.sub(r"\s+", " ", value).strip()

    def _extract_connected_state(self, texts: list[str]) -> Optional[bool]:
        joined = " | ".join(texts).lower()
        if not joined:
            return None

        if "not connected" in joined or "vpn is off" in joined:
            return False
        if "connecting" in joined:
            return None
        if (
            "connected to" in joined
            or "disconnect" in joined
            or "vpn is on" in joined
            or (" connected " in f" {joined} " and "not connected" not in joined)
        ):
            return True
        if " connect " in f" {joined} " and "disconnect" not in joined:
            return False
        return None

    def _extract_server_from_action_text(self, text: str) -> Optional[str]:
        action_patterns = (
            r"\bconnected to\b[:\s-]*(?P<server>.+)$",
            r"\bconnect to\b[:\s-]*(?P<server>.+)$",
            r"\bdisconnect(?:\s+from)?\b[:\s-]*(?P<server>.+)$",
            r"\b(?:smart|recent|current|selected)\s*location\b[:\s-]*(?P<server>.+?)\s+connect(?:ed)?\b",
            r"\b(?:smart|recent|current|selected)\s*location(?P<server>[A-Za-z][A-Za-z .()\-]{1,80})\s+connect(?:ed)?\b",
            r"^(?!not\s+connected\b)(?P<server>[A-Za-z][A-Za-z0-9 .()\-]{2,80})\s+connect(?:ed)?$",
        )
        for pattern in action_patterns:
            match = re.search(pattern, text, flags=re.IGNORECASE)
            if not match:
                continue
            candidate = self._clean_location(match.group("server"))
            if self._looks_like_location(candidate):
                return candidate
        return None

    def _extract_server_name(self, texts: list[str]) -> Optional[str]:
        direct_patterns = (
            r"\bconnected to\b[:\s-]*(?P<server>.+)$",
            r"\bconnect to\b[:\s-]*(?P<server>.+)$",
            r"\bdisconnect(?:\s+from)?\b[:\s-]*(?P<server>.+)$",
        )
        for text in texts:
            for pattern in direct_patterns:
                match = re.search(pattern, text, flags=re.IGNORECASE)
                if match:
                    candidate = self._clean_location(match.group("server"))
                    if self._looks_like_location(candidate):
                        return candidate

        compact_location_patterns = (
            r"\b(?:smart|recent|current|selected)\s*location\b[:\s-]*(?P<server>.+?)\s+connect(?:ed)?\b",
            r"\b(?:smart|recent|current|selected)\s*location(?P<server>[A-Za-z][A-Za-z .()\-]{1,80})\s+connect(?:ed)?\b",
        )
        for text in texts:
            for pattern in compact_location_patterns:
                match = re.search(pattern, text, flags=re.IGNORECASE)
                if match:
                    candidate = self._clean_location(match.group("server"))
                    if self._looks_like_location(candidate):
                        return candidate

        lowered = [t.lower().rstrip(":") for t in texts]
        for idx, lower_text in enumerate(lowered):
            if lower_text in LOCATION_LABELS and idx + 1 < len(texts):
                candidate = self._clean_location(texts[idx + 1])
                if self._looks_like_location(candidate):
                    return candidate

        return None

    def _clean_location(self, value: str) -> str:
        value = self._normalize_spaces(value)
        value = value.strip(":-|")
        value = re.sub(r"\b(vpn is on|vpn is off|connected|disconnect)\b", "", value, flags=re.IGNORECASE)
        value = self._normalize_spaces(value).strip(":-|")
        return value

    def _looks_like_location(self, value: str) -> bool:
        if not value:
            return False
        if len(value) < 3 or len(value) > 80:
            return False
        if len(value.split()) > 6:
            return False
        if not re.search(r"[A-Za-z]", value):
            return False

        lower = value.lower()
        if lower in BLOCKED_LOCATION_WORDS:
            return False
        noisy_ui_tokens = (
            "display",
            "contains",
            "controls",
            "manipulate",
            "window",
            "closes",
            "moves",
            "choose",
            "title",
            "action",
            "menu",
            "system",
            "open app",
        )
        if any(token in lower for token in noisy_ui_tokens):
            return False
        if any(word in lower for word in ("connect", "disconnect", "setting", "protocol", "help", "menu")):
            return False
        if lower.startswith("version "):
            return False

        if "," in value or " - " in value:
            return True
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9 .()\-]{2,80}", value):
            # Fallback for short location names like "Singapore"
            return True
        return False


def now_string() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def console_safe(text: object) -> str:
    value = str(text)
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    return value.encode(encoding, errors="backslashreplace").decode(encoding, errors="ignore")


def log(message: object = "") -> None:
    print(console_safe(message))


def format_debug_texts(texts: list[str], max_items: int = 80) -> str:
    shown = texts[:max_items]
    rendered = [console_safe(t) for t in shown]
    extra = len(texts) - len(shown)
    if extra > 0:
        rendered.append(f"... ({extra} more items)")
    return str(rendered)


def location_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def search_query_from_location(location: str) -> str:
    # Search works better with plain words than punctuation-heavy labels.
    normalized = re.sub(r"[^A-Za-z0-9]+", " ", location).strip()
    return normalized or location


def extract_select_location_names(texts: list[str]) -> list[str]:
    pattern = re.compile(r"^\s*select location::\s*(?P<name>.+?)\s*$", flags=re.IGNORECASE)
    values: list[str] = []
    for text in texts:
        match = pattern.match(text)
        if not match:
            continue
        name = re.sub(r"\s+", " ", match.group("name")).strip()
        if name:
            values.append(name)
    return list(dict.fromkeys(values))


def extract_tree_location_candidates(labels: list[str], reader: ExpressVpnGuiReader) -> list[str]:
    blocked = {
        "recommended",
        "favorites",
        "all",
        "smart location",
        "recent locations",
        "recommended locations",
    }
    blocked.update(x.lower() for x in ALL_REGIONS)

    values: list[str] = []
    for label in labels:
        clean = re.sub(r"\s+", " ", label).strip()
        if not clean:
            continue
        lower = clean.lower()
        if lower in blocked:
            continue
        if lower.startswith("show more "):
            continue
        if lower.startswith("select location::"):
            continue
        if not reader._looks_like_location(clean):
            continue
        values.append(clean)

    return list(dict.fromkeys(values))


def add_unique_servers(target: list[str], target_set: set[str], names: list[str]) -> int:
    added = 0
    for name in names:
        key = location_key(name)
        if key in target_set:
            continue
        target_set.add(key)
        target.append(name)
        added += 1
    return added


def is_locations_panel(texts: list[str]) -> bool:
    lower = {t.lower() for t in texts}
    return "vpn locations" in lower or "search for a city or country" in lower or "back to main list" in lower


def navigation_timeout(args: argparse.Namespace) -> float:
    return max(3.0, min(float(args.connect_timeout), float(args.navigation_timeout)))


def ui_delay(args: argparse.Namespace) -> float:
    return max(0.05, min(2.0, float(args.ui_delay)))


def ensure_locations_panel(reader: ExpressVpnGuiReader, args: argparse.Namespace) -> Optional[object]:
    window = wait_for_window(reader, timeout_sec=navigation_timeout(args), interval=args.interval)
    if window is None:
        return None

    reader.focus_window(window)
    texts = reader._collect_texts(window)
    if is_locations_panel(texts):
        return window

    ctrl, label = reader.find_choose_location_control(window)
    if ctrl is None:
        return None
    if not click_control(ctrl, label=label or "Choose another location", dry_run=args.auto_dry_run):
        return None

    time.sleep(ui_delay(args))
    window = wait_for_window(reader, timeout_sec=navigation_timeout(args), interval=args.interval)
    if window is None:
        return None

    reader.focus_window(window)
    texts = reader._collect_texts(window)
    if is_locations_panel(texts):
        return window
    return None


def go_to_main_all_locations(reader: ExpressVpnGuiReader, args: argparse.Namespace) -> Optional[object]:
    window = ensure_locations_panel(reader, args)
    if window is None:
        return None

    reader.focus_window(window)
    back_ctrl, back_label = reader.find_back_to_main_list_control(window)
    if back_ctrl is not None:
        click_control(back_ctrl, label=back_label or "Back to main list", dry_run=args.auto_dry_run)
        if not args.auto_dry_run:
            time.sleep(ui_delay(args))
            window = wait_for_window(reader, timeout_sec=navigation_timeout(args), interval=args.interval)
            if window is None:
                return None
            reader.focus_window(window)

    search_ctrl, search_label = reader.find_search_control(window)
    if search_ctrl is not None:
        click_control(search_ctrl, label=search_label or "Search", dry_run=args.auto_dry_run)
        if not args.auto_dry_run:
            time.sleep(0.2)
            send_keys("^a{BACKSPACE}")
            time.sleep(0.2)

    all_ctrl, all_label = reader._find_control_by_patterns(window, patterns=(r"^all$",))
    if all_ctrl is not None:
        click_control(all_ctrl, label=all_label or "All", dry_run=args.auto_dry_run)
        if not args.auto_dry_run:
            time.sleep(ui_delay(args))
            window = wait_for_window(reader, timeout_sec=navigation_timeout(args), interval=args.interval)
            if window is None:
                return None
            reader.focus_window(window)

    return window


def open_region_page(reader: ExpressVpnGuiReader, args: argparse.Namespace, region_name: str) -> Optional[object]:
    window = ensure_locations_panel(reader, args)
    if window is None:
        return None

    reader.focus_window(window)

    # Quick path: if we're in a country detail page, go back once.
    back_ctrl, back_label = reader.find_back_to_main_list_control(window)
    if back_ctrl is not None:
        click_control(back_ctrl, label=back_label or "Back to main list", dry_run=args.auto_dry_run)
        if not args.auto_dry_run:
            time.sleep(ui_delay(args))
            window = wait_for_window(reader, timeout_sec=navigation_timeout(args), interval=args.interval)
            if window is None:
                return None
            reader.focus_window(window)

    ctrl, label = reader.find_tree_item_control(window, region_name)
    if ctrl is None:
        # Fallback to full reset if region controls aren't visible.
        window = go_to_main_all_locations(reader, args)
        if window is None:
            return None

        ctrl, label = reader.find_tree_item_control(window, region_name)
        if ctrl is None:
            return None

    # Expand if supported, otherwise click.
    expanded = False
    method = getattr(ctrl, "expand", None)
    if callable(method) and not args.auto_dry_run:
        try:
            method()
            expanded = True
        except Exception:
            expanded = False

    if not expanded:
        click_control(ctrl, label=label or region_name, dry_run=args.auto_dry_run)

    if not args.auto_dry_run:
        time.sleep(ui_delay(args))
        window = wait_for_window(reader, timeout_sec=navigation_timeout(args), interval=args.interval)
        if window is None:
            return None
        reader.focus_window(window)

    return window


def open_region_page_full_reset(reader: ExpressVpnGuiReader, args: argparse.Namespace, region_name: str) -> Optional[object]:
    window = go_to_main_all_locations(reader, args)
    if window is None:
        return None

    ctrl, label = reader.find_tree_item_control(window, region_name)
    if ctrl is None:
        return None

    # Expand if supported, otherwise click.
    expanded = False
    method = getattr(ctrl, "expand", None)
    if callable(method) and not args.auto_dry_run:
        try:
            method()
            expanded = True
        except Exception:
            expanded = False

    if not expanded:
        click_control(ctrl, label=label or region_name, dry_run=args.auto_dry_run)

    if not args.auto_dry_run:
        time.sleep(ui_delay(args))
        window = wait_for_window(reader, timeout_sec=navigation_timeout(args), interval=args.interval)
        if window is None:
            return None
        reader.focus_window(window)

    return window


def discover_all_servers(reader: ExpressVpnGuiReader, args: argparse.Namespace) -> list[str]:
    discovered: list[str] = []
    discovered_set: set[str] = set()
    limit = args.auto_limit if args.auto_limit > 0 else None
    started_at = time.time()

    log(f"[{now_string()}] Discovering all servers from Locations > All ...")

    for region in ALL_REGIONS:
        if time.time() - started_at > args.discovery_max_seconds:
            log(f"[{now_string()}] Discovery time limit reached ({args.discovery_max_seconds}s).")
            return discovered

        log(f"[{now_string()}] Discovery region: {region}")
        region_window = open_region_page(reader, args, region)
        if region_window is None:
            region_window = open_region_page_full_reset(reader, args, region)
        if region_window is None:
            log(f"[{now_string()}] Could not open region: {region}")
            continue

        labels = reader.list_tree_item_labels(region_window)
        tree_candidates = extract_tree_location_candidates(labels, reader)
        added_from_tree = add_unique_servers(discovered, discovered_set, tree_candidates)

        countries: list[str] = []
        country_set: set[str] = set()
        for label in labels:
            clean = re.sub(r"\s+", " ", label).strip()
            if not clean:
                continue
            if clean in ALL_REGIONS:
                continue
            key = location_key(clean)
            if key in country_set:
                continue
            country_set.add(key)
            countries.append(clean)

        # Some regions expose direct selectable locations in the page itself.
        region_texts = reader._collect_texts(region_window)
        add_unique_servers(discovered, discovered_set, extract_select_location_names(region_texts))
        if limit is not None and len(discovered) >= limit:
            log(f"[{now_string()}] Discovery limit reached ({limit}).")
            return discovered[:limit]

        log(
            f"[{now_string()}] Region '{region}' countries detected: {len(countries)} "
            f"(fast_tree_added={added_from_tree})"
        )

        if added_from_tree >= args.discovery_fast_threshold:
            log(
                f"[{now_string()}] Region '{region}' fast discovery threshold reached "
                f"({added_from_tree} >= {args.discovery_fast_threshold}); skipping deep scan."
            )
            continue

        stalled = 0

        for idx, country in enumerate(countries, start=1):
            if time.time() - started_at > args.discovery_max_seconds:
                log(f"[{now_string()}] Discovery time limit reached ({args.discovery_max_seconds}s).")
                return discovered

            if idx % 10 == 0:
                log(
                    f"[{now_string()}] Discovery progress {region}: "
                    f"{idx}/{len(countries)} (servers={len(discovered)})"
                )

            window = open_region_page(reader, args, region)
            if window is None:
                window = open_region_page_full_reset(reader, args, region)
            if window is None:
                break

            ctrl, label = reader.find_tree_item_control(window, country)
            if ctrl is None:
                stalled += 1
                if stalled >= args.discovery_stall_limit:
                    log(
                        f"[{now_string()}] Discovery stalled in region '{region}' "
                        f"(no actionable country items). Moving on."
                    )
                    break
                continue

            opened = False
            method = getattr(ctrl, "expand", None)
            if callable(method) and not args.auto_dry_run:
                try:
                    method()
                    opened = True
                except Exception:
                    opened = False

            if not opened:
                click_control(ctrl, label=label or country, dry_run=args.auto_dry_run)

            if args.auto_dry_run:
                # In dry-run we can't navigate detail pages reliably; just record country.
                added = add_unique_servers(discovered, discovered_set, [country])
                stalled = 0 if added > 0 else stalled + 1
                if stalled >= args.discovery_stall_limit:
                    log(
                        f"[{now_string()}] Discovery stalled in region '{region}' "
                        f"(repeating same dry-run targets). Moving on."
                    )
                    break
                continue

            time.sleep(ui_delay(args))
            window = wait_for_window(reader, timeout_sec=navigation_timeout(args), interval=args.interval)
            if window is None:
                break
            reader.focus_window(window)
            texts = reader._collect_texts(window)

            # Country detail page typically has back control and location leaves.
            detail_names = extract_select_location_names(texts)
            if detail_names:
                added = add_unique_servers(discovered, discovered_set, detail_names)
            else:
                added = add_unique_servers(discovered, discovered_set, [country])

            stalled = 0 if added > 0 else stalled + 1
            if stalled >= args.discovery_stall_limit:
                log(
                    f"[{now_string()}] Discovery stalled in region '{region}' "
                    f"(no new servers for {stalled} items). Moving on."
                )
                break

            if limit is not None and len(discovered) >= limit:
                log(f"[{now_string()}] Discovery limit reached ({limit}).")
                return discovered[:limit]

            back_ctrl, back_label = reader.find_back_to_main_list_control(window)
            if back_ctrl is not None:
                click_control(back_ctrl, label=back_label or "Back to main list")
                time.sleep(ui_delay(args))

    log(f"[{now_string()}] Discovery complete. Servers found: {len(discovered)}")
    return discovered


def select_server_in_locations(reader: ExpressVpnGuiReader, args: argparse.Namespace, target_server: str) -> bool:
    window = go_to_main_all_locations(reader, args)
    if window is None:
        return False

    search_ctrl, search_label = reader.find_search_control(window)
    if search_ctrl is None:
        return False

    click_control(search_ctrl, label=search_label or "Search", dry_run=args.auto_dry_run)
    if args.auto_dry_run:
        log(f"DRY-RUN search: {target_server}")
        return True

    time.sleep(0.2)
    send_keys("^a{BACKSPACE}")
    send_keys(search_query_from_location(target_server))
    time.sleep(ui_delay(args))

    window = wait_for_window(reader, timeout_sec=navigation_timeout(args), interval=args.interval)
    if window is None:
        return False
    reader.focus_window(window)

    ctrl, label = reader.find_location_result_control(window, target_server)
    if ctrl is None:
        return False
    return click_control(ctrl, label=label or target_server, dry_run=args.auto_dry_run)


def try_start_connect(reader: ExpressVpnGuiReader, args: argparse.Namespace, target_server: str) -> bool:
    window = wait_for_window(reader, timeout_sec=navigation_timeout(args), interval=args.interval)
    if window is None:
        return False
    reader.focus_window(window)

    ctrl, label = reader.find_connect_control(window, target_server=target_server)
    if ctrl is None:
        ctrl, label = reader.find_connect_control(window)
    if ctrl is None:
        return False
    return click_control(ctrl, label=label or f"Connect to {target_server}", dry_run=args.auto_dry_run)


def click_control(control, label: str, dry_run: bool = False) -> bool:
    if dry_run:
        log(f"DRY-RUN click: {label}")
        return True

    for action in ("invoke", "click_input", "click"):
        method = getattr(control, action, None)
        if not callable(method):
            continue
        try:
            method()
            return True
        except Exception:
            continue

    try:
        rect = control.rectangle()
        x = int((rect.left + rect.right) / 2)
        y = int((rect.top + rect.bottom) / 2)
        mouse.click(coords=(x, y))
        return True
    except Exception:
        return False


def wait_for_window(reader: ExpressVpnGuiReader, timeout_sec: float, interval: float) -> Optional[object]:
    deadline = time.time() + max(1.0, timeout_sec)
    while time.time() <= deadline:
        window = reader.get_window()
        if window is not None:
            return window
        time.sleep(max(0.2, interval))
    return None


def wait_for_state(
    reader: ExpressVpnGuiReader,
    expected: bool,
    timeout_sec: float,
    interval: float,
    debug: bool = False,
) -> Optional[Snapshot]:
    deadline = time.time() + max(1.0, timeout_sec)
    while time.time() <= deadline:
        snapshot = reader.read_snapshot()
        if debug:
            state = "connected" if snapshot.connected is True else ("disconnected" if snapshot.connected is False else "unknown")
            msg = f"[{now_string()}] AUTO wait state={state}, server={snapshot.server or 'n/a'}"
            if snapshot.connected is None and snapshot.raw_texts:
                preview = "; ".join(snapshot.raw_texts[:8])
                msg += f", texts_preview={preview}"
            log(msg)
        if snapshot.connected is expected:
            return snapshot
        time.sleep(max(0.2, interval))
    return None


def snapshot_phase(snapshot: Snapshot) -> str:
    if snapshot.connected is True:
        return "connected"
    if snapshot.connected is False:
        return "disconnected"

    joined = " | ".join(snapshot.raw_texts).lower()
    connecting_tokens = (
        "connecting",
        "connection in progress",
        "establishing",
        "please wait",
        "trying to connect",
    )
    if any(token in joined for token in connecting_tokens):
        return "connecting"
    return "unknown"


def wait_for_connect_result(
    reader: ExpressVpnGuiReader,
    timeout_sec: float,
    interval: float,
    connecting_max_seconds: float,
    debug: bool = False,
) -> tuple[str, Optional[Snapshot]]:
    deadline = time.time() + max(1.0, timeout_sec)
    connecting_since: Optional[float] = None
    last_snapshot: Optional[Snapshot] = None

    while time.time() <= deadline:
        snapshot = reader.read_snapshot()
        last_snapshot = snapshot
        if not snapshot.found_window:
            return "window_lost", snapshot

        phase = snapshot_phase(snapshot)
        now = time.time()

        if debug:
            msg = f"[{now_string()}] AUTO connect phase={phase}, server={snapshot.server or 'n/a'}"
            if phase in ("unknown", "connecting") and snapshot.raw_texts:
                preview = "; ".join(snapshot.raw_texts[:8])
                msg += f", texts_preview={preview}"
            log(msg)

        if phase == "connected":
            return "connected", snapshot

        if phase == "connecting":
            if connecting_since is None:
                connecting_since = now
            elif now - connecting_since > max(1.0, connecting_max_seconds):
                return "connecting_timeout", snapshot
        elif phase == "unknown" and connecting_since is not None:
            if now - connecting_since > max(1.0, connecting_max_seconds):
                return "connecting_timeout", snapshot
        else:
            connecting_since = None

        time.sleep(max(0.2, interval))

    return "timeout", last_snapshot


def abort_pending_connection(reader: ExpressVpnGuiReader, args: argparse.Namespace, reason: str) -> bool:
    window = wait_for_window(reader, timeout_sec=max(5.0, args.interval * 4), interval=args.interval)
    if window is None:
        log(f"[{now_string()}] Cannot abort ({reason}): ExpressVPN window not found.")
        return False

    reader.focus_window(window)
    ctrl, label = reader.find_abort_connection_control(window)
    if ctrl is None:
        log(f"[{now_string()}] Cannot abort ({reason}): abort/disconnect control not found.")
        return False

    if not click_control(ctrl, label=label or "Abort connection", dry_run=args.auto_dry_run):
        log(f"[{now_string()}] Cannot abort ({reason}): click failed.")
        return False

    log(f"[{now_string()}] Aborted current connection attempt ({reason}).")
    if args.auto_dry_run:
        return True

    disconnected = wait_for_state(
        reader,
        expected=False,
        timeout_sec=max(8.0, min(args.connect_timeout, 20.0)),
        interval=args.interval,
        debug=args.debug,
    )
    if disconnected is None:
        log(f"[{now_string()}] Abort click sent, but disconnected state was not confirmed.")
        return False
    return True


def select_auto_target(
    options: list[QuickConnectOption],
    seen_set: set[str],
    attempted_set: set[str],
) -> Optional[QuickConnectOption]:
    if not options:
        return None

    for option in options:
        key = option.server.lower()
        if key not in seen_set and key not in attempted_set:
            return option

    for option in options:
        if option.server.lower() not in seen_set:
            return option

    return options[0]


def scroll_window(window, wheel_dist: int) -> bool:
    try:
        rect = window.rectangle()
        x = int((rect.left + rect.right) / 2)
        y = int((rect.top + rect.bottom) / 2)
        mouse.scroll(coords=(x, y), wheel_dist=wheel_dist)
        return True
    except Exception:
        return False


def extract_country_candidates(labels: list[str], reader: ExpressVpnGuiReader) -> list[str]:
    blocked = {
        "recommended",
        "favorites",
        "all",
        "smart location",
        "recent locations",
        "recommended locations",
    }
    blocked.update(x.lower() for x in ALL_REGIONS)

    values: list[str] = []
    seen: set[str] = set()
    for label in labels:
        clean = re.sub(r"\s+", " ", label).strip()
        if not clean:
            continue

        lower = clean.lower()
        if lower in blocked:
            continue
        if lower.startswith("show more "):
            continue
        if lower.startswith("select location::"):
            continue
        if any(ch.isdigit() for ch in clean):
            continue
        if " - " in clean:
            # Usually a city/state-level endpoint, not country.
            continue
        if not reader._looks_like_location(clean):
            continue

        key = location_key(clean)
        if key in seen:
            continue
        seen.add(key)
        values.append(clean)

    return values


def extract_visible_server_names(texts: list[str], reader: ExpressVpnGuiReader) -> list[str]:
    names = extract_select_location_names(texts)
    if names:
        return names

    fallback: list[str] = []
    for text in texts:
        candidate = reader._extract_server_from_action_text(text)
        if candidate:
            fallback.append(candidate)
    return list(dict.fromkeys(fallback))


def open_country_page(
    reader: ExpressVpnGuiReader,
    args: argparse.Namespace,
    region: str,
    country: str,
) -> Optional[object]:
    window = open_region_page(reader, args, region)
    if window is None:
        window = open_region_page_full_reset(reader, args, region)
    if window is None:
        return None

    ctrl, label = reader.find_tree_item_control(window, country)
    if ctrl is None:
        return None

    expanded = False
    method = getattr(ctrl, "expand", None)
    if callable(method) and not args.auto_dry_run:
        try:
            method()
            expanded = True
        except Exception:
            expanded = False

    if not expanded:
        if not click_control(ctrl, label=label or country, dry_run=args.auto_dry_run):
            return None

    if not args.auto_dry_run:
        time.sleep(ui_delay(args))
        window = wait_for_window(reader, timeout_sec=navigation_timeout(args), interval=args.interval)
        if window is None:
            return None
        reader.focus_window(window)

    return window


def is_country_list_visible(texts: list[str]) -> bool:
    lower_set = {t.lower() for t in texts}
    has_select = any(t.lower().startswith("select location::") for t in texts)
    has_back = "back to main list" in lower_set
    has_locations = "vpn locations" in lower_set
    return has_select or (has_back and has_locations)


def recover_country_list_if_needed(
    reader: ExpressVpnGuiReader,
    args: argparse.Namespace,
    region: str,
    country: str,
    force: bool,
    reason: str,
) -> Optional[object]:
    window = wait_for_window(reader, timeout_sec=navigation_timeout(args), interval=args.interval)
    snapshot: Optional[Snapshot] = None
    if window is not None:
        reader.focus_window(window)
        snapshot = reader.read_snapshot()

    if snapshot is not None:
        # If connected, we don't care about list visibility for recovery.
        if snapshot.connected is True:
            return window

        if not force and is_country_list_visible(snapshot.raw_texts):
            return window

    # Not connected and list view missing (or forced recovery) -> reopen target list.
    log(f"[{now_string()}] Recovering list view for {region}/{country} (reason={reason})")
    reopened = open_country_page(reader, args, region, country)
    if reopened is not None:
        return reopened

    window = open_country_page_full_reset(reader, args, region)
    if window is None:
        return None

    ctrl, label = reader.find_tree_item_control(window, country)
    if ctrl is None:
        return window

    expanded = False
    method = getattr(ctrl, "expand", None)
    if callable(method) and not args.auto_dry_run:
        try:
            method()
            expanded = True
        except Exception:
            expanded = False

    if not expanded:
        if not click_control(ctrl, label=label or country, dry_run=args.auto_dry_run):
            return window

    if not args.auto_dry_run:
        time.sleep(ui_delay(args))
        window = wait_for_window(reader, timeout_sec=navigation_timeout(args), interval=args.interval)
        if window is None:
            return None
        reader.focus_window(window)

    return window


def disconnect_if_needed(
    reader: ExpressVpnGuiReader,
    args: argparse.Namespace,
    events: list[ConnectionEvent],
) -> bool:
    window = wait_for_window(reader, timeout_sec=navigation_timeout(args), interval=args.interval)
    if window is None:
        return False
    reader.focus_window(window)

    snapshot = reader.read_snapshot()
    if snapshot.connected is not True:
        return True

    current_server = snapshot.server or "UNKNOWN_SERVER"
    ctrl, label = reader.find_disconnect_control(window)
    if ctrl is None:
        return False
    if not click_control(ctrl, label=label or "Disconnect", dry_run=args.auto_dry_run):
        return False

    if args.auto_dry_run:
        return True

    events.append(ConnectionEvent(timestamp=now_string(), status="disconnected", server=current_server))
    disconnected = wait_for_state(
        reader,
        expected=False,
        timeout_sec=args.connect_timeout,
        interval=args.interval,
        debug=args.debug,
    )
    return disconnected is not None


def process_country_servers_from_list(
    reader: ExpressVpnGuiReader,
    args: argparse.Namespace,
    region: str,
    country: str,
    processed_keys: set[str],
    seen_servers: list[str],
    seen_set: set[str],
    events: list[ConnectionEvent],
) -> int:
    window = open_country_page(reader, args, region, country)
    if window is None:
        return 0

    if not disconnect_if_needed(reader, args, events):
        log(f"[{now_string()}] Could not ensure disconnected state before country: {country}")
        return 0

    if not args.auto_dry_run:
        # Start near top of list to process in deterministic order.
        for _ in range(max(1, args.list_scroll_reset_steps)):
            if not scroll_window(window, wheel_dist=6):
                break
            time.sleep(ui_delay(args))

    processed_count = 0
    stalled_scrolls = 0
    country_processed: set[str] = set()
    recovery_failures = 0

    for _ in range(max(1, args.list_max_scroll_steps)):
        window = recover_country_list_if_needed(
            reader=reader,
            args=args,
            region=region,
            country=country,
            force=False,
            reason="loop_start",
        )
        if window is None:
            recovery_failures += 1
            if recovery_failures >= args.recovery_fail_limit:
                log(
                    f"[{now_string()}] Recovery failed repeatedly for {region}/{country}. "
                    "Skipping this country."
                )
                break
            time.sleep(ui_delay(args))
            continue
        recovery_failures = 0
        reader.focus_window(window)
        texts = reader._collect_texts(window)

        visible_servers = extract_visible_server_names(texts, reader)
        new_servers = []
        for server in visible_servers:
            key = location_key(server)
            if key in processed_keys or key in country_processed:
                continue
            new_servers.append(server)

        if not new_servers:
            stalled_scrolls += 1
        else:
            stalled_scrolls = 0

        for server in new_servers:
            if args.auto_limit > 0 and len(processed_keys) >= args.auto_limit:
                return processed_count

            key = location_key(server)
            window = wait_for_window(reader, timeout_sec=navigation_timeout(args), interval=args.interval)
            if window is None:
                break
            reader.focus_window(window)

            ctrl, label = reader.find_location_result_control(window, server)
            if ctrl is None:
                continue

            log(f"[{now_string()}] AUTO target: {server} ({region}/{country})")
            if not click_control(ctrl, label=label or server, dry_run=args.auto_dry_run):
                events.append(ConnectionEvent(timestamp=now_string(), status="failed_select", server=server))
                processed_keys.add(key)
                country_processed.add(key)
                recover_country_list_if_needed(
                    reader=reader,
                    args=args,
                    region=region,
                    country=country,
                    force=True,
                    reason="failed_select",
                )
                continue

            time.sleep(ui_delay(args))
            if not try_start_connect(reader, args, server):
                events.append(ConnectionEvent(timestamp=now_string(), status="failed_start", server=server))
                processed_keys.add(key)
                country_processed.add(key)
                recover_country_list_if_needed(
                    reader=reader,
                    args=args,
                    region=region,
                    country=country,
                    force=True,
                    reason="failed_start",
                )
                continue

            if args.auto_dry_run:
                processed_keys.add(key)
                country_processed.add(key)
                processed_count += 1
                continue

            connect_status, connected_snapshot = wait_for_connect_result(
                reader,
                timeout_sec=args.connect_timeout,
                interval=args.interval,
                connecting_max_seconds=args.connecting_max_seconds,
                debug=args.debug,
            )
            if connect_status != "connected":
                if connect_status == "connecting_timeout":
                    log(
                        f"[{now_string()}] Connecting state exceeded {args.connecting_max_seconds}s for {server}. "
                        "Aborting and moving to next location."
                    )
                    events.append(ConnectionEvent(timestamp=now_string(), status="failed_connecting_timeout", server=server))
                    abort_pending_connection(
                        reader,
                        args,
                        reason=f"connecting>{args.connecting_max_seconds}s for {server}",
                    )
                elif connect_status == "timeout":
                    events.append(ConnectionEvent(timestamp=now_string(), status="failed_timeout", server=server))
                    abort_pending_connection(reader, args, reason=f"connect timeout for {server}")
                elif connect_status == "window_lost":
                    events.append(ConnectionEvent(timestamp=now_string(), status="failed_window_lost", server=server))
                    recover_country_list_if_needed(
                        reader=reader,
                        args=args,
                        region=region,
                        country=country,
                        force=True,
                        reason="window_lost",
                    )
                    processed_keys.add(key)
                    country_processed.add(key)
                    processed_count += 1
                    continue
                else:
                    events.append(ConnectionEvent(timestamp=now_string(), status="failed", server=server))

                processed_keys.add(key)
                country_processed.add(key)
                processed_count += 1
                recover_country_list_if_needed(
                    reader=reader,
                    args=args,
                    region=region,
                    country=country,
                    force=True,
                    reason=f"failed_{connect_status}",
                )
                continue

            connected = connected_snapshot or reader.read_snapshot()
            final_server = connected.server or server
            events.append(ConnectionEvent(timestamp=now_string(), status="connected", server=final_server))
            if final_server.lower() not in seen_set:
                seen_set.add(final_server.lower())
                seen_servers.append(final_server)

            if not args.keep_connected:
                disconnect_if_needed(reader, args, events)
                recover_country_list_if_needed(
                    reader=reader,
                    args=args,
                    region=region,
                    country=country,
                    force=True,
                    reason="post_disconnect",
                )

            processed_keys.add(key)
            country_processed.add(key)
            processed_count += 1

        if stalled_scrolls >= args.list_scroll_stall_limit:
            break

        if args.auto_dry_run:
            # Prevent endless loops in dry-run where no scrolling/clicking happens.
            if new_servers:
                continue
            break

        if not scroll_window(window, wheel_dist=-6):
            break
        time.sleep(ui_delay(args))

    return processed_count


def run_auto_all_servers_from_list(
    args: argparse.Namespace,
    reader: ExpressVpnGuiReader,
    seen_servers: list[str],
    seen_set: set[str],
    events: list[ConnectionEvent],
) -> None:
    processed_keys: set[str] = set()

    for region in ALL_REGIONS:
        if args.auto_limit > 0 and len(processed_keys) >= args.auto_limit:
            break

        log(f"[{now_string()}] LIST traversal region: {region}")
        window = open_region_page(reader, args, region)
        if window is None:
            window = open_region_page_full_reset(reader, args, region)
        if window is None:
            log(f"[{now_string()}] Could not open region: {region}")
            continue

        labels = reader.list_tree_item_labels(window)
        countries = extract_country_candidates(labels, reader)
        if not countries:
            # Fallback: treat visible tree locations as country-like entry points.
            countries = extract_tree_location_candidates(labels, reader)

        log(f"[{now_string()}] Region '{region}' list entries: {len(countries)}")
        for country in countries:
            if args.auto_limit > 0 and len(processed_keys) >= args.auto_limit:
                break
            processed_in_country = process_country_servers_from_list(
                reader=reader,
                args=args,
                region=region,
                country=country,
                processed_keys=processed_keys,
                seen_servers=seen_servers,
                seen_set=seen_set,
                events=events,
            )
            if processed_in_country > 0:
                log(
                    f"[{now_string()}] Completed {processed_in_country} servers from {region}/{country} "
                    f"(total={len(processed_keys)})"
                )

def run_auto_mode(
    args: argparse.Namespace,
    reader: ExpressVpnGuiReader,
    seen_servers: list[str],
    seen_set: set[str],
    events: list[ConnectionEvent],
) -> None:
    log(
        f"[{now_string()}] Automatic mode enabled: rounds={args.auto_rounds}, "
        f"timeout={args.connect_timeout}s, connecting_max={args.connecting_max_seconds}s"
    )
    if args.auto_all_servers:
        log(
            "Automatic mode scope: ALL servers "
            f"(nav_timeout={args.navigation_timeout}s, ui_delay={args.ui_delay}s, "
            f"list_scroll_steps={args.list_max_scroll_steps}, list_stall={args.list_scroll_stall_limit}, "
            f"recovery_fail_limit={args.recovery_fail_limit})"
        )
    else:
        log("Automatic mode scope: quick locations")
    if args.auto_dry_run:
        log("Automatic mode is in DRY-RUN (no clicks).")

    if args.auto_all_servers:
        run_auto_all_servers_from_list(args, reader, seen_servers, seen_set, events)
        return

    attempted_servers: set[str] = set()

    for round_idx in range(1, args.auto_rounds + 1):
        ts = now_string()
        log(f"[{ts}] AUTO round {round_idx}/{args.auto_rounds}")

        window = wait_for_window(reader, timeout_sec=args.connect_timeout, interval=args.interval)
        if window is None:
            log(f"[{now_string()}] ExpressVPN window not found. Stopping auto mode.")
            break

        reader.focus_window(window)
        snapshot = reader.read_snapshot()

        if snapshot.connected is True:
            current_server = snapshot.server or "UNKNOWN_SERVER"
            log(f"[{now_string()}] Already connected: {current_server}")
            if current_server != "UNKNOWN_SERVER" and current_server.lower() not in seen_set:
                seen_servers.append(current_server)
                seen_set.add(current_server.lower())
            if not args.keep_connected:
                ctrl, label = reader.find_disconnect_control(window)
                if ctrl is None:
                    log(f"[{now_string()}] Disconnect button not found. Stopping auto mode.")
                    break
                if not click_control(ctrl, label=label or "Disconnect", dry_run=args.auto_dry_run):
                    log(f"[{now_string()}] Failed to click Disconnect. Stopping auto mode.")
                    break
                if not args.auto_dry_run:
                    events.append(ConnectionEvent(timestamp=now_string(), status="disconnected", server=current_server))
                    disconnected = wait_for_state(
                        reader,
                        expected=False,
                        timeout_sec=args.connect_timeout,
                        interval=args.interval,
                        debug=args.debug,
                    )
                    if disconnected is None:
                        log(f"[{now_string()}] Timed out waiting for disconnected state.")
                        break
                    time.sleep(args.interval)

        window = wait_for_window(reader, timeout_sec=args.connect_timeout, interval=args.interval)
        if window is None:
            log(f"[{now_string()}] ExpressVPN window disappeared. Stopping auto mode.")
            break

        reader.focus_window(window)
        options = reader.list_quick_connect_options(window)
        if not options:
            location_ctrl, location_label = reader.find_choose_location_control(window)
            if location_ctrl is not None:
                click_control(location_ctrl, label=location_label or "Choose another location", dry_run=args.auto_dry_run)
                time.sleep(args.interval)
                window = reader.get_window()
                if window is not None:
                    options = reader.list_quick_connect_options(window)

        target = select_auto_target(options, seen_set, attempted_servers)
        if target is None:
            log(f"[{now_string()}] No clickable server targets found. Stopping auto mode.")
            break

        log(f"[{now_string()}] AUTO target: {target.server} ({target.label})")
        attempted_servers.add(target.server.lower())
        if not click_control(target.control, label=target.label, dry_run=args.auto_dry_run):
            log(f"[{now_string()}] Failed to click target: {target.server}.")
            break

        if args.auto_dry_run:
            continue

        connect_status, connected_snapshot = wait_for_connect_result(
            reader,
            timeout_sec=args.connect_timeout,
            interval=args.interval,
            connecting_max_seconds=args.connecting_max_seconds,
            debug=args.debug,
        )
        if connect_status != "connected":
            if connect_status == "connecting_timeout":
                log(
                    f"[{now_string()}] Connecting state exceeded {args.connecting_max_seconds}s for {target.server}. "
                    "Aborting and moving to next location."
                )
                events.append(ConnectionEvent(timestamp=now_string(), status="failed_connecting_timeout", server=target.server))
                abort_pending_connection(
                    reader,
                    args,
                    reason=f"connecting>{args.connecting_max_seconds}s for {target.server}",
                )
            elif connect_status == "timeout":
                log(f"[{now_string()}] Timed out waiting for connected state for target: {target.server}.")
                events.append(ConnectionEvent(timestamp=now_string(), status="failed_timeout", server=target.server))
                abort_pending_connection(reader, args, reason=f"connect timeout for {target.server}")
            elif connect_status == "window_lost":
                log(f"[{now_string()}] ExpressVPN window disappeared during connect attempt.")
                events.append(ConnectionEvent(timestamp=now_string(), status="failed_window_lost", server=target.server))
                break
            else:
                log(f"[{now_string()}] Connection attempt failed for target: {target.server} ({connect_status}).")
                events.append(ConnectionEvent(timestamp=now_string(), status="failed", server=target.server))
            continue

        connected = connected_snapshot or reader.read_snapshot()
        server = connected.server or target.server or "UNKNOWN_SERVER"
        events.append(ConnectionEvent(timestamp=now_string(), status="connected", server=server))
        log(f"[{now_string()}] Connected: {server}")
        if server != "UNKNOWN_SERVER" and server.lower() not in seen_set:
            seen_servers.append(server)
            seen_set.add(server.lower())

        if not args.keep_connected and round_idx < args.auto_rounds:
            window = reader.get_window()
            if window is None:
                log(f"[{now_string()}] Window not found before disconnect step.")
                break
            reader.focus_window(window)
            ctrl, label = reader.find_disconnect_control(window)
            if ctrl is None:
                log(f"[{now_string()}] Disconnect button not found after connecting.")
                break
            if not click_control(ctrl, label=label or "Disconnect"):
                log(f"[{now_string()}] Failed to click Disconnect after connection.")
                break
            events.append(ConnectionEvent(timestamp=now_string(), status="disconnected", server=server))
            disconnected = wait_for_state(
                reader,
                expected=False,
                timeout_sec=args.connect_timeout,
                interval=args.interval,
                debug=args.debug,
            )
            if disconnected is None:
                log(f"[{now_string()}] Timed out waiting for disconnected state.")
                break
            time.sleep(args.interval)


def write_csv(path: Path, events: list[ConnectionEvent]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["timestamp", "status", "server"])
        for event in events:
            writer.writerow([event.timestamp, event.status, event.server])


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Monitor ExpressVPN GUI and collect connected servers.",
    )
    parser.add_argument(
        "--window-title-regex",
        default=r"(?i).*\bExpressVPN\b.*",
        help="Regex used to find the ExpressVPN window title.",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=2.0,
        help="Polling interval in seconds (default: 2).",
    )
    parser.add_argument(
        "--csv-out",
        default="connected_servers.csv",
        help="Path to save event log CSV (default: connected_servers.csv).",
    )
    parser.add_argument(
        "--no-csv",
        action="store_true",
        help="Do not write CSV output.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Print extracted GUI text for troubleshooting.",
    )
    parser.add_argument(
        "--status-every",
        type=float,
        default=10.0,
        help="Print periodic status every N seconds (default: 10).",
    )
    parser.add_argument(
        "--max-loops",
        type=int,
        default=0,
        help="Run a fixed number of polling loops, then exit (default: 0 = infinite).",
    )
    parser.add_argument(
        "--auto",
        action="store_true",
        help="Automatically click ExpressVPN GUI controls to connect and collect servers.",
    )
    parser.add_argument(
        "--auto-all-servers",
        action="store_true",
        help="In --auto mode, discover and iterate through all servers from Locations > All.",
    )
    parser.add_argument(
        "--auto-rounds",
        type=int,
        default=5,
        help="Number of automatic connection rounds in --auto mode (default: 5).",
    )
    parser.add_argument(
        "--connect-timeout",
        type=float,
        default=45.0,
        help="Seconds to wait for connect/disconnect state transitions in --auto mode (default: 45).",
    )
    parser.add_argument(
        "--connecting-max-seconds",
        type=float,
        default=5.0,
        help="If state stays 'connecting' longer than this, abort and try next location (default: 5).",
    )
    parser.add_argument(
        "--keep-connected",
        action="store_true",
        help="In --auto mode, keep connection active between rounds and at the end.",
    )
    parser.add_argument(
        "--auto-dry-run",
        action="store_true",
        help="In --auto mode, show intended clicks without actually clicking.",
    )
    parser.add_argument(
        "--auto-limit",
        type=int,
        default=0,
        help="Limit number of auto targets (useful with --auto-all-servers). 0 means no limit.",
    )
    parser.add_argument(
        "--navigation-timeout",
        type=float,
        default=4.0,
        help="Max seconds for GUI navigation waits (default: 4).",
    )
    parser.add_argument(
        "--ui-delay",
        type=float,
        default=0.1,
        help="UI settle delay after clicks/typing in seconds (default: 0.1).",
    )
    parser.add_argument(
        "--discovery-max-seconds",
        type=float,
        default=900.0,
        help="Max seconds for all-server discovery before stopping (default: 900).",
    )
    parser.add_argument(
        "--discovery-stall-limit",
        type=int,
        default=20,
        help="Stop a region if this many discovery items add no new servers (default: 20).",
    )
    parser.add_argument(
        "--discovery-fast-threshold",
        type=int,
        default=10,
        help="If fast tree discovery adds this many servers in a region, skip deep per-country scan (default: 10).",
    )
    parser.add_argument(
        "--list-max-scroll-steps",
        type=int,
        default=80,
        help="Max downward scroll steps per country list while visiting servers (default: 80).",
    )
    parser.add_argument(
        "--list-scroll-stall-limit",
        type=int,
        default=8,
        help="Stop scrolling a country list after this many steps with no new servers (default: 8).",
    )
    parser.add_argument(
        "--list-scroll-reset-steps",
        type=int,
        default=10,
        help="Upward scroll steps used to reset near top before iterating a country list (default: 10).",
    )
    parser.add_argument(
        "--recovery-fail-limit",
        type=int,
        default=3,
        help="Skip a country after this many consecutive list recovery failures (default: 3).",
    )
    return parser.parse_args()


def run_monitor(args: argparse.Namespace) -> int:
    reader = ExpressVpnGuiReader(window_title_regex=args.window_title_regex)
    seen_servers: list[str] = []
    seen_set: set[str] = set()
    events: list[ConnectionEvent] = []

    last_connected: Optional[bool] = None
    last_server: Optional[str] = None
    last_window_found = True
    last_status_print = 0.0
    loop_count = 0

    log(f"[{now_string()}] Monitoring ExpressVPN GUI...")
    log("Press Ctrl+C to stop and print the connected server list.")

    if args.auto:
        run_auto_mode(args, reader, seen_servers, seen_set, events)
    else:
        try:
            while True:
                loop_count += 1
                snapshot = reader.read_snapshot()
                ts = now_string()

                if not snapshot.found_window:
                    should_print = last_window_found or (time.time() - last_status_print >= args.status_every)
                    if should_print:
                        log(f"[{ts}] ExpressVPN window not found. Waiting...")
                        last_status_print = time.time()
                    last_window_found = False
                    time.sleep(args.interval)
                    continue

                last_window_found = True

                if args.debug:
                    payload = format_debug_texts(snapshot.raw_texts)
                    log(f"[{ts}] DEBUG texts ({len(snapshot.raw_texts)}): {payload}")

                if snapshot.connected is True:
                    server = snapshot.server or "UNKNOWN_SERVER"
                    if last_connected is not True or server != last_server:
                        log(f"[{ts}] Connected: {server}")
                        events.append(ConnectionEvent(timestamp=ts, status="connected", server=server))
                    key = server.lower()
                    if key not in seen_set and server != "UNKNOWN_SERVER":
                        seen_servers.append(server)
                        seen_set.add(key)
                    last_connected = True
                    last_server = server

                elif snapshot.connected is False:
                    if last_connected is True:
                        log(f"[{ts}] Disconnected")
                        events.append(ConnectionEvent(timestamp=ts, status="disconnected", server=last_server or ""))
                    last_connected = False
                    last_server = None

                else:
                    if time.time() - last_status_print >= args.status_every:
                        candidate = snapshot.server or "n/a"
                        log(
                            f"[{ts}] State unknown (window found, texts={len(snapshot.raw_texts)}, "
                            f"server_candidate={candidate}). Use --debug for details."
                        )
                        last_status_print = time.time()

                if time.time() - last_status_print >= args.status_every:
                    state = "connected" if last_connected else ("disconnected" if last_connected is False else "unknown")
                    current = last_server or "n/a"
                    log(f"[{ts}] Status: {state}, current_server={current}")
                    last_status_print = time.time()

                if args.max_loops > 0 and loop_count >= args.max_loops:
                    log(f"[{ts}] Reached --max-loops={args.max_loops}. Exiting.")
                    break

                time.sleep(args.interval)

        except KeyboardInterrupt:
            log("")
            log(f"[{now_string()}] Stopped.")

    log("")
    log("Connected servers (unique, in first-seen order):")
    if seen_servers:
        for idx, server in enumerate(seen_servers, start=1):
            log(f"{idx}. {server}")
    else:
        log("No connected servers detected.")

    if not args.no_csv:
        csv_path = Path(args.csv_out).resolve()
        write_csv(csv_path, events)
        log("")
        log(f"Saved event log: {csv_path}")

    return 0


if __name__ == "__main__":
    sys.exit(run_monitor(parse_args()))
