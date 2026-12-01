# Dylan Page GTA 6 clipper

Turns a marathon VOD into ready-to-review 9:16 clips: facecam on top, gameplay below, burned-in
English subtitles, a unique thumbnail per clip, and a caption draft with `#DylanPage`.

**It never posts anything.** Watch every clip in `review.html` and fix the caption before you post.

## Setup (once)
```powershell
cd D:\dylan-clipper
py -3.12 -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
```
ffmpeg must be on PATH (it already is on this PC).
For Twitch VODs, chat-based scoring also needs
[TwitchDownloaderCLI](https://github.com/lay295/TwitchDownloader/releases) on PATH. Without it the
script scores on audio only. YouTube VODs get their chat through yt-dlp.

## 1. Set the facecam position (once per stream layout)
```powershell
.\.venv\Scripts\python clipper.py calibrate "<VOD URL>" --at 0:30:00
```
Open `calibrate.png`. Each yellow line marks 0.1 of the width or height. Read off the facecam box and put it
into `config.json` â†’ `facecam` as `x, y, w, h` fractions. `gameplay` is the part of the game shown
underneath.

Layouts (`"layout"` in config, or `--layout`):
- `split`: facecam on top, gameplay below (default; keeps Dylan the main focus)
- `facecam`: facecam only, full screen (good for reaction / talking moments)
- `center`: plain center crop (use this if he's full-screen on camera)

## 2. Make clips
```powershell
# a 3-hour section of the marathon, up to 12 clips
.\.venv\Scripts\python clipper.py run "<VOD URL>" --start 2:00:00 --end 5:00:00

# just list the moments it would pick, without rendering
.\.venv\Scripts\python clipper.py run "<VOD URL>" --start 2:00:00 --end 5:00:00 --dry-run

# local file
.\.venv\Scripts\python clipper.py run D:\vods\day1.mp4 --top 20
```
It never downloads the full video. For a URL it:
1. downloads only the **audio** of the section (low bitrate, 8 pieces at a time) and the live chat, if the VOD has one,
2. picks the top moments,
3. downloads **only those 40-second pieces** of video (in parallel) and renders them.

A 20-minute section with 3 reels takes about 3–5 minutes. YouTube limits each connection to about 2× playback speed,
which is why the downloads are split up and run side by side.

Useful options: `--seconds 30` (reel length, default 40), `--top 5` (number of reels), `--no-chat` (skip chat),
`--dry-run` (only list the moments), `--layout facecam` (camera only).

Output goes to `output/<name>/`, one set per clip:
- `clip_01.mp4`: the 1080Ã—1920 clip
- `clip_01.jpg`: its thumbnail (a frame at the peak moment, different for each clip)
- `clip_01.txt`: caption draft, source timestamp and transcript
- `review.html`: lets you watch every clip with its caption on one page

## How moments are picked
For each second it combines how busy chat is (with extra weight for messages like "LMAO", "KEKW" or "clip it")
and how loud the audio is compared with the surrounding 2 minutes. It takes the top peaks, spaced at
least one clip length apart. Each clip starts `seconds_before_peak` seconds before the peak, and the peak
is moved back by `chat_lag_seconds` because chat reacts late.

## Before posting each clip (campaign rules)
- Dylan is the main focus for the whole clip. Drop the clip if it's mostly gameplay.
- Nothing misleading or out of context.
- The caption describes what actually happens, in English, and includes `#DylanPage`.
- No added watermark or branding. No collab post. Post from your own gaming/streamer account.
- No bots, and no AI voices or AI footage. The automatic subtitles here are allowed.

## Upload to Instagram

When you're ready to post a reel, give it the caption and hashtags at that moment:
```powershell
cd D:\dylan-clipper; .\.venv\Scripts\python publish.py output\akHGlswhaYI_10800 --clip 3 --caption "They try to fix the sink with a plunger" --tags "#GTA6 #Funny"
```
- `#DylanPage` is added automatically if you leave it out.
- Add `--dry-run` to see the final caption without posting.
- A reel that has already been posted is never posted again (`posted.json` keeps track).
- The cover image is the reel's peak moment, so every reel gets a different cover.

### One-time setup (about 15 minutes, done by you)
1. **Instagram app → Settings → Account type → switch to Creator** (free).
2. **Link it to a Facebook Page:** in Instagram, Settings → Accounts Center → connect a Facebook Page.
   Create a Page if you don't have one; it can be empty.
3. **developers.facebook.com → My Apps → Create App** (type "Business"). Add the **Instagram** product
   (choose the "API setup with Facebook login" option).
4. In the app go to **App settings → Basic**, and put the App ID and App Secret into `D:\dylan-clipper\.env`:
   ```
   FB_APP_ID=...
   FB_APP_SECRET=...
   ```
5. **Tools → Graph API Explorer**: select your app, add the permissions `instagram_basic`,
   `instagram_content_publish`, `pages_show_list` and `pages_read_engagement`, then click **Generate Access Token**
   and approve.
6. Run this and paste that token when asked (it stays hidden):
   ```powershell
   cd D:\dylan-clipper; .\.venv\Scripts\python ig_setup.py
   ```
   It saves a 60-day token and your Instagram ID into `.env`. Run it again every ~2 months to renew.

While the app stays in development mode it can only post to accounts that are admins of the app (you),
which is all you need. Keep `.env` private, because it can post to your account.

## Telegram bot

Send a YouTube link to your bot, get the reels back, and reply to a reel to post it on Instagram.

| You send | Bot does |
|---|---|
| a YouTube link | scans the whole VOD and sends the 5 best reels |
| `<link> 4:00:00 5:00:00 3` | only that part, 3 reels |
| reply to a reel: `They land on a cruise ship \| #GTA6 #Funny` | posts it to Instagram (#DylanPage added) |
| `/upload 2 caption \| #tags` | posts reel 2 of the last batch |
| `/status`, `/cancel`, `/help` | |

Setup, once: create a bot with @BotFather (`/newbot`), copy its token, then run
`.\.venv\Scripts\python tg_setup.py --clipboard` and press Start on your bot when asked.
Only your Telegram account can use it.

Start it with `run_bot.bat` (double-click). It runs while that window is open and restarts itself if it crashes.

## Campaigns (rules per campaign)

Each campaign is one file in `campaigns/` (see `campaigns/dylan-page-gta6.json`). The bot matches a link to a
campaign by its YouTube channel and uses that campaign's:
- allowed channel(s) and footage dates (`footage_from` / `footage_to`; set the time zone, e.g. `-05:00` = US Eastern),
- required hashtags (added automatically), blocked caption words, English-only check,
- reel length and the streamer's facecam position (`layout`),
- reminders shown before posting (rules a computer can't check, like "Dylan is the main focus").

Before every upload, `publish.py` runs the campaign check and refuses to post if anything fails. It also keeps
`work/posted_all.json` so the same moment is never posted twice. Links from a channel with no campaign are refused.
To add a campaign, copy the Dylan Page file, change the values, and set the facecam box with `clipper.py calibrate`.
