# Jarvis

A webcam chatbot in your browser that runs on [Ollama](https://ollama.com) on your own computer.
Talk to him hands-free, and he answers out loud and can see through your camera.

Starts with **listening on**, **voice on**, **speed 2**, and the **screen kept awake**.

## What you need

- A Windows, Mac or Linux computer with Ollama installed and running.
- A vision model: `ollama pull qwen3.5:4b` (and `ollama pull qwen3.5:9b` for the smarter one).
- Chrome or Edge for hands-free talking. Typing works in any browser.

Jarvis talks to Ollama on **the computer you open the site on**, so use the site on the
computer that runs Ollama. It won't work on a phone unless that phone runs Ollama.

## Deploy to Vercel

1. Go to [vercel.com/new](https://vercel.com/new) and import this GitHub repo.
2. Leave every setting as it is (no framework, no build command) and click **Deploy**.
3. Note your site's address, for example `https://jarvis-abc123.vercel.app`.

## One-time setup on your computer

Ollama only answers web pages it has been told to trust. Tell it to trust your site
(use your own address, with no slash at the end):

**Windows (PowerShell):**
```
setx OLLAMA_ORIGINS "https://jarvis-abc123.vercel.app"
```
**Mac:**
```
launchctl setenv OLLAMA_ORIGINS "https://jarvis-abc123.vercel.app"
```

Then quit Ollama (system tray or menu bar) and open it again. The site's **Settings**
shows this command with your address already filled in.

The first time you click **Start Jarvis**, Chrome may ask to let the site access apps on
this device. Click **Allow**: that is how it reaches Ollama.

Only add your own site's address. Any site you add here can use your Ollama.

## Staying awake and running

- The screen won't dim or lock while Jarvis is open and the tab is in front
  ("screen awake off" turns this off).
- Browsers pause tabs that are hidden or minimized. When you come back, Jarvis turns
  the screen lock, camera and listening back on by himself.
- Battery saver can stop the screen from being kept awake.

## Commands (say or type)

| Command | What it does |
|---|---|
| `voice on` / `voice off` | Hands-free listening ("stop listening" too) |
| `speak on` / `speak off` | Jarvis's voice ("mute", "unmute") |
| `video on` / `video off` | The camera |
| `think on` / `think off` | Thinking step: smarter but slower |
| `speed 2`, `talk faster`, `speed normal` | How fast he talks (0.5 to 5) |
| `model 9b` / `model 4b` | Switch between the smart and the fast model |
| `headphones on` / `off` | Keep listening while he talks, so you can talk over him |
| `screen awake on` / `off` | Keep the screen from going dark |
| `stop` | Cut him off and clear queued questions |

He can also tell the time, set timers, check the weather, do exact maths, open websites
and web searches, and save a photo to your Downloads folder.

## Privacy

Ollama, the camera and your conversation stay on your computer. Chrome and Edge do speech
recognition by sending your audio to Google or Microsoft.

## Run it without the website

`python start_jarvis.py` serves the page at `http://localhost:8765` and opens it.
No Ollama setup is needed for that address.
