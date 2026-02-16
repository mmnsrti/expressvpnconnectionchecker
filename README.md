# ExpressVPN GUI Connection Checker (Windows)

This project monitors the **ExpressVPN desktop GUI** on Windows and records which server locations were connected.

It does **not** use ExpressVPN APIs.  
It reads visible text from the app window using Windows UI Automation.

## Requirements

- Windows
- Python 3.9+
- ExpressVPN desktop app running

Install dependencies:

```powershell
python -m pip install -r requirements.txt
```

## Usage

Run:

```powershell
python .\expressvpn_gui_monitor.py
```

Then:

- Keep ExpressVPN window open/visible.
- Connect/disconnect or switch locations as needed.
- Press `Ctrl+C` when finished.

The script prints:

- Real-time connection changes
- Final unique list of connected servers

It also writes `connected_servers.csv` by default.

## Fully automatic mode

This mode clicks the ExpressVPN GUI for you and runs connection rounds automatically.

```powershell
python .\expressvpn_gui_monitor.py --auto --auto-rounds 5 --interval 1 --connect-timeout 45
```

To iterate through **all** servers from `Locations > All`:

```powershell
python .\expressvpn_gui_monitor.py --auto --auto-all-servers --interval 1 --connect-timeout 45 --connecting-max-seconds 5
```

Useful auto flags:

```powershell
python .\expressvpn_gui_monitor.py --auto --auto-rounds 3 --no-csv
python .\expressvpn_gui_monitor.py --auto --auto-rounds 3 --keep-connected
python .\expressvpn_gui_monitor.py --auto --auto-rounds 3 --auto-dry-run
python .\expressvpn_gui_monitor.py --auto --auto-rounds 5 --connecting-max-seconds 5
python .\expressvpn_gui_monitor.py --auto --auto-all-servers --auto-limit 10
python .\expressvpn_gui_monitor.py --auto --auto-all-servers --ui-delay 0.1 --navigation-timeout 4
python .\expressvpn_gui_monitor.py --auto --auto-all-servers --list-max-scroll-steps 120 --list-scroll-stall-limit 10
python .\expressvpn_gui_monitor.py --auto --auto-all-servers --recovery-fail-limit 3
```

## Useful options

```powershell
python .\expressvpn_gui_monitor.py --interval 1
python .\expressvpn_gui_monitor.py --csv-out .\logs\session1.csv
python .\expressvpn_gui_monitor.py --no-csv
python .\expressvpn_gui_monitor.py --debug
python .\expressvpn_gui_monitor.py --status-every 5
python .\expressvpn_gui_monitor.py --max-loops 10 --no-csv
```

## Notes

- If the script cannot find the app window, ensure the title contains `ExpressVPN` and the window is visible (not minimized to tray).
- If detection is weak, run with `--debug` to inspect extracted UI text and adjust rules in `expressvpn_gui_monitor.py`.
- The script now prints periodic status (default every 10s), so if state remains `unknown`, the text extraction from your local GUI likely needs tuning.
- In automatic mode, if a target times out, the script tries another available quick location in the next round.
- In automatic mode, if `connecting` stays longer than `--connecting-max-seconds` (default 5s), the script aborts that attempt and moves to the next location.
- In `--auto-all-servers` mode, the script navigates the GUI list directly (regions -> countries -> state/city servers) and does not use search.
- Use `--auto-limit` for short test runs before full traversal.
- For speed/reliability tuning in list traversal, use `--ui-delay`, `--navigation-timeout`, `--list-max-scroll-steps`, and `--list-scroll-stall-limit`.
- If the server/country list page closes during failures, the script now auto-recovers and re-opens the same region/country list when not connected.
- If ExpressVPN runs as Administrator, run Python terminal as Administrator too.
