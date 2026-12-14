# Remote Screen

See, hear and control your home computer from your own website, from any Wi-Fi or cell data.

```
 phone / laptop ── this website (Vercel) ──┐
                                            ├── Supabase project "Remote Screen" (login + matchmaking)
 home computer  ── Remote Screen app ──────┘
       └──── screen, sound, mouse and keyboard go directly between them (WebRTC) ────┘
```

| Path | What it is |
|---|---|
| `index.html`, `config.js` | The website. Vercel serves these from the repo root. |
| `computer/agent.py` | The home-computer program (source). |
| `.github/workflows/build-apps.yml` | Builds the program into ready-to-run apps on every change. |
| `supabase/remote_screen_policies.sql` | Channel security rules. Already applied. |

## 1. Your login

In Supabase, open the **Remote Screen** project. Go to **Authentication → Users → Add user →
Create new user**, enter your email and a password, and tick **Auto Confirm User**.
(Already done if you followed the setup.)

## 2. The website

Every push to `main` redeploys it on Vercel. Open your site and sign in.

## 3. The home computer (no Python needed)

1. Download the app from this repo's **Releases** page (on the right side of the repo, or
   `github.com/Domuty/Jarvis/releases/latest`):
   - **Windows:** `RemoteScreen-Windows.exe`
   - **Mac (Apple silicon, M1 or newer):** `RemoteScreen-Mac.zip`
2. Run it:
   - **Windows:** double-click it. If you see "Windows protected your PC", click **More info → Run anyway**.
   - **Mac:** unzip it, right-click **RemoteScreen**, choose **Open**, and confirm. If it's blocked, go to
     **System Settings → Privacy & Security → Open Anyway**. Then allow **Terminal** under **Screen
     Recording** and **Accessibility** in the same place, and run it again.
3. The first time, it asks for your email and password and remembers them.
4. When it says `Online. Open your website to connect.`, you're set. Leave the window open.

**Start automatically when the computer turns on (optional):**

- **Windows:** press Win+R, type `shell:startup`, press Enter, and put a shortcut to the .exe in that folder.
- **Mac:** go to **System Settings → General → Login Items** and add RemoteScreen.

<details><summary>Run from source instead (any OS, including Intel Macs and Linux)</summary>

Install Python 3.10+, then in the `computer` folder run `start-windows.bat` or `start-mac.command`,
or `pip install -r requirements.txt` followed by `python agent.py`.
</details>

## What it does

- **Keeps the computer awake** while it runs, and keeps the screen on while someone is connected.
  (A laptop with its lid closed will still sleep.)
- **Smooth / Sharp picture:** Smooth is real video at up to 30 fps. Sharp is crisp still images, for reading small text.
- **Multiple monitors:** pick which screen to show from the menu on the website's bar. It only appears when the computer has more than one.
- **Sound:** tap 🔇 on the website to hear the computer.
  - Windows and Linux: works out of the box.
  - Mac: install the free [BlackHole](https://existential.audio/blackhole/) driver, then create a Multi-Output
    Device in **Audio MIDI Setup** containing your speakers and BlackHole, and set it as your output.
    The app picks up BlackHole by itself.
- **Game mode (🎮 Game, on a computer or Chromebook):** captures your mouse and keyboard like a game does.
  Mouse movement is sent raw, so aiming and turning work. Keys are sent as held-down hardware keys,
  so holding W moves you, W+D moves diagonally, and Shift/Space/Ctrl work. The picture switches to
  720p at 60 fps. **Hold Esc** to leave Game mode; a quick Esc press goes to the game.
  Notes: game controls are for Windows computers. If a game runs "as administrator", run Remote
  Screen as administrator too, or Windows blocks the input. Expect some delay over the internet,
  so it's fine for casual play but not ideal for competitive matches. Remote-play tools like this
  are generally fine with Fortnite's anti-cheat, but that's Epic's call, not something I can guarantee.
- **Game controllers:** connect an Xbox, PlayStation or Switch Pro controller to the device you're
  using (USB or Bluetooth; press a button once so the browser sees it). The PC sees it as an Xbox
  controller, so games like Fortnite work with it, and up to 4 controllers are supported. It works in any mode.
  The PC needs the free **ViGEmBus** driver once: on the PC, right-click the tray icon → **Install
  controller driver** (or type `c` + Enter in the app window), click through the installer, then restart
  Remote Screen. Windows only.
- **⚡ GPU (graphics-card video):** on by default. The graphics card makes the video instead of the
  processor (NVIDIA, AMD or Intel), for less delay and a steadier 60 fps. If the PC has no supported
  graphics card it uses the processor automatically. Hover over or long-press ⚡ GPU to see which one is in use.
  Turn it off if the picture ever looks wrong.
- **Automatic updates** (app builds only): checks this repo's Releases when it starts and every 6 hours.
  New builds download in the background, are tested, and install with a quick restart only while
  nobody is connected. Check now from the tray icon (**Check for updates**) or type `u` + Enter.
  The repo must be public for this to work. To turn it off, add `"auto_update": false` to the app's config.json.
- **Disconnect everyone:**
  - **Windows:** right-click the Remote Screen icon near the clock → **Disconnect everyone**.
    The icon turns red and new connections are blocked until you choose **Allow connections**.
    The icon is green while someone is connected, and you get a notification when someone connects.
  - **Any computer:** in the app's window, type `d` and press Enter to disconnect everyone, `a` and Enter to allow again,
    or `q` and Enter to quit.

## Using it

| On a phone | Does |
|---|---|
| Tap | Left click |
| Long-press | Right click |
| Drag with one finger | Click and drag |
| Two-finger swipe | Scroll |
| ⌨︎ | Phone keyboard |
| 🔇 / 🔊 | Sound off / on |
| Screen menu | Which monitor to show |
| Smooth / Sharp | Picture mode |
| Low / Med / High | Picture quality. Use Low on slow cell data |
| ⚡ GPU | Graphics-card video on/off |
| 🎮 Game | Game mode (mouse and keyboard only; hold Esc to exit) |
| 🖱 slider | Mouse sensitivity in Game mode, 0.2× to 3× (double-click the number to reset to 1×) |
| ▾ | Hide the bar so the screen fills the window. Tap ▴ in the bottom-right corner to bring it back |
| ↻ | Reconnect |

On a laptop or Chromebook, the mouse, trackpad, scroll wheel and keyboard work normally.
The bottom-right corner shows the live frame rate.

## Troubleshooting

- **"Your computer is offline":** the app isn't running, the computer is asleep or off, or it's signed in to a different account.
- **"Remote access is paused":** someone chose Disconnect everyone on the computer. Choose Allow connections there.
- **Wrong email or password in the app:** the app removes the saved login and asks again next time.
  The login is stored in `%APPDATA%\RemoteScreen` on Windows and `~/Library/Application Support/RemoteScreen` on a Mac.
- **Works on Wi-Fi but not on cell data:** some mobile networks block direct connections. Add a TURN relay
  (e.g. metered.ca or Cloudflare Realtime TURN) to `config.js` → `iceServers`, and as `"ice_servers"` in the
  app's config.json.
- **Sound button does nothing:** hover over or long-press 🔇 to see why sound isn't available.

## Security

- Only your Supabase login can reach your computer. The SQL rules tie the channel to your account.
- The publishable key in `config.js` is meant to be public. Your password is never in the website.
- Use a strong password. Anyone who has it can control your computer.
