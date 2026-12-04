# Simple Telegram Music Bot (Flat Structure)

Saari files ek hi folder mein hain — koi subfolder nahi, isliye GitHub app se
ek-ek karke upload karna aasan hai.

## Files
- config.py — env variables
- clients.py — bot, assistant, pytgcalls, mongo setup
- db.py — Mongo mein users/chats track karta hai (broadcast ke liye)
- helpers.py — smallcaps text helpers
- music_queue.py — per-chat queue aur now-playing state
- nowplaying.py — thumbnail se "Now Playing" card image banata hai
- youtube.py — YouTube search + audio link (riteshyt API: DOWNLOAD_API_URL / DOWNLOAD_API_KEY env)
- play.py — saare commands aur buttons (/start, /play, /skip, /pause, /resume, /stop, /id, /broadcast)
- app.py — sab start karta hai (isi ko run karna hai), keep-alive ping bhi isi mein hai
- generate_session.py — assistant ki STRING_SESSION banane ke liye
- requirements.txt, Dockerfile, sample.env

## Setup

1. **Credentials lo**: API_ID/API_HASH (my.telegram.org), BOT_TOKEN (@BotFather),
   MONGO_DB_URI (mongodb.com free cluster), LOG_GROUP_ID aur OWNER_ID (@userinfobot)

2. **STRING_SESSION banao**: `python3 generate_session.py` chalao (alag account use karo)

3. **SUPPORT_URL / CHANNEL_URL**: apne support group aur update channel ka link
   sample.env mein daal do — yeh /start message ke buttons mein use hote hain.

4. **GitHub pe upload**: is folder ki saari files apne repo mein daal do (sab root mein, koi folder nahi banana)

5. **Render pe deploy**: New + > Web Service > Docker > Environment tab mein
   sample.env ke saare variables bharo > Deploy.
   `RENDER_EXTERNAL_URL` khaali chhod do — Render khud set kar deta hai, bot
   isi URL ko har `PING_INTERVAL` seconds mein ping karke sula hone se bachta hai.

6. **Group setup**: Bot aur Assistant dono ko group mein add karo, VC start karo, `/play <song>` try karo

## Commands
- `/play <song>` — gaana bajao ya queue mein daalo (agar pehle se kuch baj raha ho)
- `/skip` — agla gaana
- Autoplay: queue khatam hone par YouTube ke Mix / related list se alag-alag gaane (KartikMusic jaisa), repeat nahi; `/autoplayon` `/autoplayoff`
- `/pause` / `/resume`
- `/stop` — VC se nikal jao, queue clear
- `/id` — apni aur group ki ID
- `/reload` (sirf group admin/owner) — check karta hai bot admin hai ya nahi
- `/broadcast <msg>` (sirf OWNER_ID) — sab users ko message bhejo
- `/addvd` (sirf OWNER_ID) — agli image/video/gif jo bhejoge, wahi ab se `/start` message ke saath sabko jayegi
- `/delvd` (sirf OWNER_ID) — `/start` message se set kiya hua media hata deta hai

- `/vplay <song>` / `/cvplay <song>` — VC mein video (assistant screen share)
- `/fplay` — group mein bhejo, bot ek button dega; button se bot ka DM khulta hai, wahan apna video bhejo ya kahi se bhi forward karo — wahi video usi group ke VC mein assistant screen share se chalega (max size `FPLAY_MAX_MB`, default 300)
- Autoplay har VC me shuru se OFF hai; admin `/autoplayon` kare tab ON
- `/autoglobaloff` / `/autoglobalon` (sirf OWNER_ID) — autoplay sabke liye band / wapas allowed
- Owner command koi aur use kare to "you are not a owner"
- `/channelplay` ab channel id, @username ya link (t.me/name, t.me/c/..., t.me/+invite) teeno se link hota hai (bot channel me admin ho)
- `/cfplay` (group me) — linked channel (`/channelplay`) ke VC me apna video; `/fplayon` `/fplayoff` ke andar
- Now Playing ka `close` button sirf requester / group admin / owner dabaa sakta hai
- `/` menu me saare commands (owner wale bhi) dikhte hain
- `/fv` (DM me) — agar group ke button ke baad bot ne video na maanga ho to ye likho, bot video maangega
- `/fplayoff` / `/fplayon` (sirf OWNER_ID) — fplay poore bot me band / chalu (vplay ke switch se alag)
- `/lock all` / `/unlock all` (group admin, ban/restrict right chahiye) — group lock / unlock
- Koi bhi VC end kare to bot group me "VC ended" + kisne end kiya (naam) bhejta hai
- fplay: DM me video download hote waqt progress `35/100` dikhta hai, 100 hote hi play

## Note
`/skip` `/pause` `/resume` `/stop` sirf group admin ya OWNER_ID use kar sakte hain — normal user sirf `/play` use kar sakta hai.

## "Peer id invalid" error fix
Yeh error tab aata tha jab assistant account ke pyrogram session mein us
group ka peer/access_hash cache nahi hota tha (kyunki assistant sirf VC join
karta hai, normal messages nahi padhta). Ab `app.py` startup par ek baar
`assistant.get_dialogs()` chala kar sab groups/channels ka peer cache kar
leta hai, aur agar phir bhi kabhi yeh error aaye to play.py automatically
dialogs refresh karke ek baar retry karta hai.

## Naye modules
- `commands.py` — queue/playback controls, auth, sudo, block/blacklist, group management, /ping /stats /bug /json, settings panels, channel play, broadcast modes, /addassistant /assistantlist /removeassistant, /pic
- `assistants.py` — multi-assistant pool (khali assistant ko hi group milta hai)
- `store.py` — sudo/block/auth/chat-settings ka DB + cache

## Naya (help ▷ pages, /song, ping card)
- Help ke kisi bhi category page par **Back** ke side me **▷** button hai — dabane par Ping / Play / Shuffle / Seek / Song / Speed ke buttons khulte hain, har ek ka apna help page (◁ se wapas)
- `/song <naam ya YouTube link>` — pehle thumbnail ke saath details card, neeche **MP3 / MP4** button; MP3 = audio file, MP4 = video file (sirf wahi user dabaa sakta hai jisne command diya)
- `/ping` — photo (`PING_IMG_URL`) + pong ms + uptime/ram/cpu/disk/py-tgcalls ping, neeche **Support** button (`SUPPORT_URL`)
- `/speed` `/playback` (group) aur `/cspeed` `/cplayback` (linked channel)
- `/start` par user ke message par random reaction lagta hai (ab /start msg delete nahi hota)

## Update 2
- Now Playing: close ki jagah 🗑 dustbin, -15s / 15s+ ke bich **Repo** button (link = `SOURCE_URL`, text = `REPO_BUTTON_TEXT` env/config), thumbnail poora (crop nahi, neeche naam nahi; YouTube ho to maxres)
- VC start par "♻️ ᴠσɪᴄє ᴄʜᴧᴛ sᴛᴧʀᴛєᴅ!", VC end par "⚠️ ᴠɪᴅєσ ᴄʜᴧᴛ єηᴅєᴅ + duration"
- /stop /end ya ■ button: "⏹️ ᴘʟᴧʏʙᴧᴄᴋ sᴛσᴘᴘєᴅ ᴧηᴅ ᴄʟєᴧʀєᴅ ʙʏ <user>" (user ka naam blue link)
- VC end/kick hone par us group ka assistant apne aap idle (queue/progress clear) — song stop kiye bina bhi
