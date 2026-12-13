# Remote Screen

See and control your home computer from your own website, from any Wi-Fi or cell data.

```
 phone / laptop ── this website (Vercel) ──┐
                                            ├── Supabase project "Remote Screen" (login + matchmaking)
 home computer  ── computer/agent.py ──────┘
       └──── screen + mouse/keyboard go directly between them (WebRTC, peer-to-peer) ────┘
```

| Path | What it is |
|---|---|
| `index.html`, `config.js` | The website. Vercel serves these from the repo root. |
| `computer/` | The program that runs on the computer you want to control. Vercel doesn't serve it. |
| `supabase/remote_screen_policies.sql` | Channel security rules. Already applied to the Supabase project. |

Supabase is already configured: the project exists, its URL and key are in `config.js` and
`computer/config.example.json`, and the security rules are applied.

## 1. Create your login (1 minute, once)

In the Supabase dashboard, open the **Remote Screen** project. Go to **Authentication → Users →
Add user → Create new user**, enter your email and a strong password, and tick **Auto Confirm User**.

Recommended: under **Authentication → Sign In / Providers**, turn **off** "Allow new users to sign up".
Strangers couldn't reach your computer anyway (each login only gets its own private channel),
but this keeps the project tidy.

## 2. Deploy the website

If this repo is already linked to a Vercel project, every push deploys automatically.
Otherwise, go to vercel.com/new, import this repo, leave every setting as it is, and click **Deploy**.

## 3. Start the program on your home computer

1. Install **Python 3.10+** from python.org. On Windows, tick "Add Python to PATH".
2. Download this repo (green **Code** button → **Download ZIP**) and unzip it.
3. Open the `computer` folder and start it:
   - **Windows:** double-click `start-windows.bat`
   - **Mac:** right-click `start-mac.command`, choose **Open**, and confirm (first time only).
     Then allow Terminal under **System Settings → Privacy & Security → Screen Recording** and
     **Accessibility**, and start it again.
4. The first time, it asks for the email and password from step 1 and remembers them.
   When you see `Online. Open your website to connect.`, it's ready.

Keep the computer awake: turn off sleep in its power settings.

**Start automatically (optional):**

- **Windows:** press Win+R, type `shell:startup`, and put a shortcut to `start-windows.bat` there.
- **Mac:** go to **System Settings → General → Login Items** and add `start-mac.command`.

## Using it

Open your Vercel site, sign in, and your screen appears.

| On a phone | Does |
|---|---|
| Tap | Left click |
| Long-press | Right click |
| Drag with one finger | Click and drag |
| Two-finger swipe | Scroll |
| ⌨︎ | Phone keyboard |
| Ctrl / Alt / Win⌘, then a key | Shortcuts (e.g. Ctrl, then C) |
| Double-tap Win/⌘ | Windows key |
| Smooth / Sharp | Picture mode (see below) |
| Low / Med / High | Picture quality. Use Low on slow cell data |
| ↻ | Reconnect |

On a laptop or Chromebook, the mouse, trackpad, scroll wheel and keyboard work normally.

### Picture modes

- **Smooth** (default): real video, up to 30 fps. It adapts to your connection and uses
  less data. Text can look a little soft while things move.
- **Sharp:** crisp still images, best for reading small text. Up to 20 fps on Med and 30 on High.

The status in the bottom-right corner shows the live frame rate. On Windows, the start script also
installs `dxcam`, a much faster screen grabber. The program window says which one it's using
when you connect.

## Troubleshooting

- **"Your computer is offline":** the program isn't running, the computer is asleep, or it signed in with a different account. Check the program's window.
- **Wrong email or password on the computer:** delete `computer/config.json` and start it again.
- **Works on Wi-Fi but not on cell data:** some mobile networks block direct connections. Add a free TURN relay (e.g. metered.ca or Cloudflare Realtime TURN) to *both* `config.js` → `iceServers` and `computer/config.json` → `ice_servers`:
  ```json
  { "urls": "turn:YOUR-TURN-HOST:3478", "username": "…", "credential": "…" }
  ```
- **Emoji and accented letters** may not type. Plain letters, numbers and symbols do.

## Security

- Only your Supabase login can reach your computer. The SQL rules tie the channel to your account.
- The publishable key in `config.js` is meant to be public. Your password is never in the website.
- `computer/config.json` holds your password and is git-ignored. Never commit it.
