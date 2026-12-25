# AndroiX (Waydroid source-এর ওপর patch)

**Debian package:** `scripts/build-deb.sh` — বিস্তারিত `docs/USER_GUIDE.md`।

এই tree = `waydroid-main` (commit `a1a1936a7ed74e1537deeb3420302997869d8a4d`, tools 1.6.3) + `androix.patch`।
স্ট্যাটাস: **Phase 6** — runtime/session lifecycle (Phase 3), X11 display backend (Phase 4), multi-window (Phase 5) এবং **কিবোর্ড, মাউস, টাচ, pointer capture ও বাংলা/Unicode ইনপুট** (Phase 6)। Bridge build ও test হয়েছে (Ubuntu 24.04, Xvfb); **আসল Android image-এর সঙ্গে চালানো হয়নি**।

## Split APK (Phase 6)

```sh
androix app install app.apk      # .apks, .xapk, .apkm ও একইভাবে
```

AndroiX Manager → Install app…, file manager-এ double-click, এবং window-তে drag & drop-ও কাজ করে। ডিভাইসের CPU ও density অনুযায়ী split বাছা হয়; সব ভাষার split রাখা হয়। XAPK-এর OBB `Android/obb/<package>`-এ যায়। Encrypted (পুরনো) `.apkm` সমর্থিত নয়।

## Profile ও Android OS management (Phase 5)

```sh
sudo androix profile add work --type vanilla          # vanilla | gapps | foss | custom
sudo androix profile add mine --type custom --images /path/to/folder   # system.img + vendor.img
sudo androix profile rename work office               # data সরানো হয় না
androix profile info [NAME]                           # Android version, patch, size
sudo androix profile os-remove NAME [--backup]        # OS মোছে, app data থাকে; সক্রিয় হলে --active
sudo androix profile add NAME                         # মোছা OS আবার ইনস্টল
sudo androix profile remove NAME [--backup]           # শুধু নিষ্ক্রিয় প্রোফাইল
```

GUI: AndroiX Manager → Profiles।

## Image profile: Vanilla ও Google Services (Phase 9)
```bash
androix profile list                      # কোন প্রোফাইল আছে, কোনটা সক্রিয় (*)
sudo androix profile add gapps            # ডাউনলোড + checksum যাচাই (vanilla থাকা অবস্থায়)
androix stop
sudo androix profile switch gapps         # --backup দিলে আগে বর্তমান প্রোফাইলের ব্যাকআপ
androix start
androix profile certify                   # GApps: Google-এ রেজিস্টার করার ID
sudo androix profile verify [NAME]        # image বদলেছে কিনা
sudo androix profile backup [NAME]        # ~/AndroiX-backups/
sudo androix profile restore <ফোল্ডার>    # বর্তমান data মুছে না, *.before-restore-* নামে রাখে
sudo androix profile remove NAME          # শুধু নিষ্ক্রিয় প্রোফাইল
```
বিস্তারিত ও GApps certification: `docs/PHASE9_REPORT.md`।

## Build / test / install
```bash
sudo scripts/install-deps-debian13.sh --runtime --build --bridge-dev   # Debian 13 (--dry-run দিয়ে আগে দেখুন)
make bridge                                                 # build/bridge/androix-bridge + androix-test-client (meson+ninja)
make test                                                   # 328 test; bridge test-এর জন্য Xvfb x11-apps (xwd) (+ openbox xdotool) লাগে, না থাকলে skip
sudo make install && sudo make install_apparmor             # bridge build করা থাকলে সেটাও /usr/lib/androix/bin-এ যায
```

## ব্যবহার (Phase 4: window-সহ)
```bash
androix doctor                 # "X11 display backend" লাইনটা দেখুন (bridge আছে কিনা, DISPLAY, MIT-SHM)
androix display test           # Android ছাড়াই: ৫ সেকেন্ডের synthetic window; FPS ও bridge CPU ছাপে (bridge ঠিক আছে কিনা বোঝার জন্য)
androix start                  # bridge চালু → X11 window → session + container → Android boot → পুরো UI চাওয়া
androix start --size 1600x900 --fullscreen      # window মাপ / fullscreen (F11 দিয়ে toggle)
androix start --dpi 144        # X11 DPI override; Android density = DPI×160/96 (144→240); সরাসরি: --density 240
androix show                   # window বন্ধ করলে (শুধু window লুকায়, Android চলতে থাকে) ফেরত আনে
androix display status [--json]   # window, FPS (presented/committed), dropped, bridge CPU, Android কোন Wayland global bind করেছে, GPU/acceleration অবস্থা
androix display probe          # X display কী দেয়: DPI, MIT-SHM, refresh rate
sudo androix display software-render on     # GPU node বাদ, Android software render (wl_shm পথ); আবার: off
androix stop                   # session + container + X11 window সব বন্ধ
```
- Window-এর `X` চাপলে window লুকায় (Android চলতে থাকে); `androix show` বা desktop entry-র "Show AndroiX window" ফেরত আনে।
- Log: `~/.local/state/androix/bridge.log`; পরিসংখ্যান JSON: `$XDG_RUNTIME_DIR/androix-bridge.stats.json`।
- `--present put-image` (ধীর, যেকোনো X সার্ভারে চলে) / `shm-fd` (zero-copy MIT-SHM, ডিফল্ট `auto`)।
- systemd: `androix-desktop.service` (+ `androix-bridge.service`) = window-সহ autostart; `androix-session.service` = headless। দুটো একসাথে চলে না (`Conflicts=`)। unit-এ `DISPLAY`/`XAUTHORITY` user manager-এ থাকা চাই: `systemctl --user import-environment DISPLAY XAUTHORITY`।
- G1-র জন্য (Android কোন protocol চায়): `androix-bridge --wire-log -v 2> ~/wire.log &` তারপর `WAYLAND_DISPLAY=androix-0 androix start --no-bridge`।

## ব্যবহার (Phase 5: multi-window)
```bash
androix mode                   # এখন কোন মোড (সংরক্ষিত ও চলমান)
androix mode multi             # প্রতিটি Android অ্যাপ আলাদা X11 window; চলমান session থাকলে restart হয় (--no-restart: শুধু সেট)
androix mode desktop           # আগের মতো: Android-এর পুরো ডেস্কটপ একটি window-এ
androix start --mode multi     # একবারে শুরু করা (এটাই আপনার নতুন সংরক্ষিত পছন্দ হয়)
androix app launch com.android.settings   # multi মোডে অ্যাপ খুলুন: নিজের window, title, আইকন ও WM_CLASS সহ
androix windows [--json]       # bridge এখন কোন কোন window দেখাচ্ছে (id, title, package, মাপ, অবস্থা, z-order)
androix display status         # multi মোডে window-এর তালিকাও দেখায়
```
- মোড `~/.config/androix/display.json`-এ থাকে; এক রানের জন্য `ANDROIX_MODE=multi androix start`। Android-কে মোড জানায় `persist.waydroid.multi_windows` (true/false)।
- multi মোডে `androix start` Android-এর পুরো UI চায় না (`showFullUI` বাদ) — অ্যাপ নিজে খুলতে হয় (Launcher: Phase 8)।
- Window বন্ধ (`X`/Alt+F4) = Android-কে সেই task বন্ধ করতে বলা; Android বন্ধ না করলে window থাকে। (desktop মোডে আগের মতো শুধু লুকায়।)
- Minimize করা window-এ bridge frame callback দেয় না → Android সেই window-এর জন্য আঁকা থামায়।
- `WM_CLASS` = `waydroid.<package>` (যেমন `waydroid.com.android.settings`) — user_manager-এর `.desktop`-এর নামের সঙ্গে মেলে (GNOME গ্রুপিং; পুরো কাজ Phase 10)। আইকন `~/.local/share/waydroid/data/icons/<package>.png` থেকে।

## Phase 1 (নতুন prompt): Multi-Window ঠিক করা
**কারণ:** bridge-এ `wl_subcompositor` ছিল না। Waydroid-এর hwcomposer সেটা না পেলে `persist.waydroid.multi_windows` true থাকলেও multi-window **নিজেই বন্ধ করে দেয়**, তাই সব অ্যাপ এক window-তে থাকত।

**দ্বিতীয় bug:** সব অ্যাপ একটাই Android display শেয়ার করে। কোনো window-কে size পাঠালে hwcomposer পুরো display resize করে। তাই multi মোডে অ্যাপ-window-কে সবসময় `0x0` configure পাঠানো হয়।

- multi মোডে bridge এখন `wl_subcompositor` + `wp_viewporter` দেয় ও layer-গুলো নিজে composite করে (`bridge/src/compose.c`)। X window = অ্যাপের layer-গুলোর সীমানা। desktop মোডের path অপরিবর্তিত।
- Focus: X window focus করলে Android সেই task সামনে আনে। Close: task বন্ধ হয়। Minimize: compositing থেমে থাকে।
- Resize/maximize: ছবি **scale** হয় (aspect রেখে), অ্যাপ নতুন size-এ relayout করে **না**। relayout চাইলে Android-এর ভেতরের caption/কিনারা টানুন; X window সঙ্গে বদলায়।
- সীমা: Android-এর ভেতরে একটি task অন্যটিকে **পুরোপুরি** ঢেকে ফেললে ঢাকা task-এর window চলে যেতে পারে (hwcomposer ঢাকা layer পাঠায় না)। আসল Android image-এ এখনও পরীক্ষা হয়নি।
- Test: `tests/test_subsurface.py` (নকল hwcomposer = `bridge/test/sub-client.c`)।

```bash
androix mode multi        # session restart হবে
androix app launch com.android.settings
androix app launch <আরেকটা package>
androix windows           # দুটো window দেখা যাবে
grep -E "subcompositor|viewporter" ~/.local/state/androix/bridge.log
```

## Phase 3 (নতুন prompt): Graphics ও Performance

- **GPU toggle:** `sudo androix display gpu on|off`, তারপর `androix restart`। GUI: Manager → Status → "GPU acceleration"। পুরনো `software-render on|off`-ও চলে।
- **যাচাই:** `androix display gpu status` তিনটা আলাদা জিনিস দেখায়: setting, শেষ start-এ কী প্রয়োগ হয়েছে (`waydroid.prop`), আর Android আসলে কী পাঠাচ্ছে (bridge-এর GPU/software frame count)।
- **Fallback:** GPU node না থাকলে, NVIDIA proprietary driver হলে, বা bridge-এর `--probe-gpu` ব্যর্থ হলে software rendering।
- **linux-dmabuf v3** (`bridge/src/dmabuf.c`): ARGB/XRGB/ABGR/XBGR8888, RGB565, এক plane। GBM দিয়ে পড়ে X11-এ দেখানো হয় — প্রতি frame-এ একবার CPU copy হয়, **zero-copy নয়**। YUV/multi-plane নেই।
- **wl_drm:** করা হয়নি। hwcomposer এটা ব্যবহার করে না (Mesa-র পুরনো protocol)।
- **wl_subcompositor:** Phase 1 থেকে আছে (multi mode)।
- **xdg popup:** hwcomposer popup বানায় না; কেউ চাইলে সাথে সাথে `popup_done` (আগে connection কেটে যেত)। আসল popup window নেই।
- Desktop mode-এও minimized window-কে frame callback দেওয়া হয় না (CPU/GPU সাশ্রয়)।
- **Untested:** আসল GPU, আসল Android, `meson` build, GBM path, GTK switch।

## Phase 4 (নতুন prompt): Clipboard, Drag & Drop, USB

```bash
androix clipboard off          # বন্ধ; আবার: on (আগের direction-এ ফেরে)। GUI: Manager → Devices
androix drop --default share   # drop করা ফাইলের কাজ: open (ডিফল্ট) | share | save
androix drop photo.jpg app.apk # window-তে drag & drop করলে যা হয়
androix usb                    # যুক্ত USB device
sudo androix usb allow 1a86:7523   # Android-কে দিন (input/wireless device হলে --force)
sudo androix usb deny 1a86:7523
```
- **Clipboard:** শুধু text, সর্বোচ্চ 1 MiB।
- **Drag & Drop:** `.apk` ইনস্টল হয়। অন্য ফাইল Android-এর `Download/AndroiX`-এ কপি হয়; একটি ফাইল হলে open/share, একাধিক হলে শুধু কপি। ফোল্ডার ও `.apks/.xapk/.apkm` (Phase 6) নেওয়া হয় না। উৎস ফাইল user-ই পড়ে, root শুধু file descriptor পায়।
- **USB:** allow না করা পর্যন্ত কিছু যায় না। প্রথম device allow করার পর `androix restart` লাগে (`android.hardware.usb.host`)। hub আর PC-তে mounted storage সবসময় আটকানো। খোলা/বন্ধ 2 সেকেন্ডের মধ্যে ধরা পড়ে। এটা শুধু Android USB Host API: **pendrive Android storage হিসেবে mount হয় না**।
- Bridge dropped ফাইল `PATH`-এর `androix`-কে দেয়; source tree থেকে চালালে `ANDROIX_DROP_HANDLER=/path/waydroid.py` সেট করুন।
- **Untested:** আসল Android image ও আসল USB hardware-এ কিছুই চালানো হয়নি।

## Gaming input — Phase 1: Keyboard ও WASD (নতুন prompt)
Game mode চালু থাকলে mapped key-গুলো Android-এ key হিসেবে না গিয়ে **touch** হিসেবে যায়। ডিফল্টে বন্ধ, তাই সাধারণ typing আগের মতোই।

```bash
androix input game on            # off | toggle; অথবা window-তে Ctrl+Alt+G
androix input game               # বর্তমান key map
androix input game joystick 18 72 14   # X Y radius (window-এর %; radius উচ্চতার %)
androix input game map m 50 40   # M চাপলে (50%, 40%) জায়গায় touch
androix input game unmap q
androix input game reset
```
- WASD ও Arrow key: একটি virtual joystick (diagonal সহ; বিপরীত key একে অন্যকে বাতিল করে)।
- ডিফল্ট button (X%, Y%): Space 88,72; Shift 76,86; Ctrl 90,89; Enter 93,50; E 77,58; R 82,42; F 69,72; Q 66,56। গেমভেদে position মিলিয়ে নিতে হবে (visual editor: Phase 3)।
- একসঙ্গে joystick + ৮টি button। Key ছাড়লে, window focus হারালে বা game mode বন্ধ করলে সব touch ছেড়ে দেওয়া হয়।
- Alt/Super shortcut ও unmapped key আগের মতো কাজ করে। গেমের chat-এ লিখতে game mode বন্ধ করুন।
- **Untested:** আসল Android image ও গেমে চালানো হয়নি।

### Phase 2: Mouse ও Camera
Game mode চালু হলে cursor capture হয়: mouse নাড়ালে camera drag (touch), click গুলো game button।

- ছাড়া: `Esc` বা `Ctrl+Alt+P`; আবার capture: `Ctrl+Alt+P`। ছাড়া অবস্থায় mouse সাধারণ mouse (গেমের menu-তে click করা যায়)।
- ডিফল্ট: Left 87,60; Right 94,34; Middle 72,40; camera শুরু 62,30। বদলাতে `androix input game map mouse-left X Y`।

```bash
androix input game look 62 30        # camera drag কোথা থেকে শুরু হবে
androix input game sensitivity 150   # 10..500
androix input game speed 80          # pointer lock করা app-এ mouse speed, 10..500
androix input game mouse pointer     # camera touch বন্ধ, mouse সাধারণ mouse (ডিফল্ট touch)
```
- Camera finger zone-এর প্রান্তে পৌঁছালে তুলে আবার শুরুর জায়গায় বসে; mouse 300ms স্থির থাকলে ওঠে।
- Capture অবস্থায় scroll wheel ও side button কিছু করে না। Alt+Tab কাজ না করলে আগে `Esc`।

## ব্যবহার (Phase 6: ইনপুট)
```bash
androix input                        # সেটিং ও hotkey
androix input set pointer touch      # mouse | touch
androix input set right-click back   # secondary | back
androix input set keyboard raw       # Android-এর নিজের IME; auto = host IME (বাংলা)
androix input set hardware-keyboard off   # গেমে touch control দেখাবে; on = PC keyboard (ডিফল্ট)
androix input hotkey back ctrl+b     # back home recents menu fullscreen release-pointer; none = বন্ধ
androix input type "বাংলা লেখা"
```
ডিফল্ট hotkey: Back `Alt+Left`, Home `Alt+Home`, Recents `Alt+Up`, Menu `Alt+Down`, Fullscreen `F11`, pointer ছাড়া `Ctrl+Alt+P`। বিস্তারিত ও সীমা: `docs/PHASE6_REPORT.md`।

### Hardware keyboard অন/অফ
`off` করলে Android আর PC keyboard দেখতে পায় না, তাই গেম ফোনের মতো touch control দেখায় এবং on-screen keyboard আসে। Settings অ্যাপের Devices পাতাতেও switch আছে। বদলানোর পর `androix stop && androix start` দিন।

`off` অবস্থায় PC থেকে কোনো key Android-এ যায় না: টাইপিং, `androix input type`, Back/Home/Recents/Menu hotkey ও right-click Back কাজ করে না। Game mode (`Ctrl+Alt+G`, key থেকে touch) আগের মতো থাকে।

যাচাই: `sudo androix shell dumpsys input | grep wayland_keyboard` — `off` অবস্থায় device তালিকায় এটি থাকার কথা নয়।

## ব্যবহার (Phase 8: অ্যাপ, Settings, Launcher)
```bash
androix app install file.apk        # ইনস্টল / একই key হলে ডেটা রেখে আপডেট (AndroiX বন্ধ থাকলে চালু করে)
androix app update file.apk         # শুধু আগে থেকে ইনস্টল থাকলে
androix app remove <package>        # আনইনস্টল
androix app clear <package>         # সব ডেটা মোছা (আগে জিজ্ঞেস করে; -y দিলে করে না)
androix app list [--user] [--json]  # --user: নিজে ইনস্টল করা সব অ্যাপ
androix app info <package|file.apk>
androix app set-default-handler     # .apk ডাবল-ক্লিকে AndroiX
androix settings [PAGE]             # main, wifi, display, apps, language, about ... (-h দেখুন)
androix settings --package <pkg>    # একটি অ্যাপের App info
androix launcher                    # Android home
androix launcher list               # ইনস্টল করা launcher
androix launcher set-default <package/activity>
```
ডাবল-ক্লিকে ফল desktop notification-এ আসে। Split APK (`.apks/.xapk/.apkm`) সমর্থিত নয়।

## ব্যবহার (Phase 7: অডিও ও clipboard)
```bash
androix clipboard                     # বর্তমান setting
androix clipboard both|to-android|to-host|off   # সাথে সাথে কার্যকর; শুধু text, সর্বোচ্চ 1 MiB
androix audio                         # sound server, Android-এর playback/record stream
androix audio latency --seconds 20    # Android-এ sound চালু রেখে (server যা জানায়)
androix audio test [--mic]            # Android যে socket পায় সেটাতেই tone / mic পরীক্ষা
```
`both` / `to-android` অবস্থায় Android window focus পেলেই PC-র clipboard (password থাকলে সেটাও) Android-এ যায়।

## ব্যবহার (Phase 3: headless)
```bash
androix doctor                 # kernel(binder)/dependency/service/permission যাচাই; কিছু ফেল করলে exit code 1
sudo androix init              # image নামানো ও config (engine-এর init, অপরিবর্তিত)
androix start --headless       # session + container চালু, Android boot না হওয়া পর্যন্ত অপেক্ষা (ডিফল্ট 300s)
androix status [--json]        # exit 0 = session চলছে, 3 = চলছে না
androix log [--session] [-n N] [--no-follow]
sudo androix shell             # Android-এর ভেতরে shell (lxc-attach; root লাগে)
androix restart                # stop + start, আগের mode (headless) মনে রাখে
androix stop
```
- `--headless` ছাড়া `androix start` এখন X11 bridge চালায় (উপরে)। bridge না থাকলে/`DISPLAY` না থাকলে কারণ বলে থামে, চুপচাপ headless-এ নামে না।
- Session log: `~/.local/state/androix/session.log` (`androix log --session`); engine/container log: `androix log`।
- Autostart (ঐচ্ছিক): `mkdir -p ~/.config/androix && echo 'ANDROIX_SESSION_ARGS=--headless' > ~/.config/androix/session.conf && systemctl --user enable --now androix-session.service`
- Root service: `androix-container.service` (D-Bus activation-এ নিজে চালু হয়)।

## অ্যাপ আইকন
Repo-র **রুটে** (`Makefile`-এর পাশে) `icon.png` নামে যে PNG রাখবেন, সেটাই AndroiX-এর অ্যাপ আইকন (আইকন-থিম নাম `androix`)।
- `make install` (বা শুধু `sudo make install_icons`) ছবিটাকে বর্গাকার করে (স্বচ্ছ ফাঁকা অংশ ছেঁটে, মাঝখানে বসিয়ে, ৪% মার্জিন) `/usr/share/icons/hicolor/<N>x<N>/apps/androix.png`-এ বসায়: 16, 22, 24, 32, 48, 64, 96, 128, 192, 256, 512 (ছবির চেয়ে বড় মাপ বাদ — upscale হয় না)।
- ছবি বর্গাকার হওয়া জরুরি নয়; স্বচ্ছ (transparent) ব্যাকগ্রাউন্ড হলে সবচেয়ে ভালো। PNG ছাড়া অন্য ফাইল দিলে `make install` ত্রুটি দিয়ে থামে।
- সব `.desktop`/menu/directory ফাইল ও init উইন্ডো `Icon=androix` ব্যবহার করে — তাই আইকন বদলাতে শুধু `icon.png` বদলে আবার `sudo make install_icons` চালান।
- Pillow (`python3-pil`, `install-deps-debian13.sh --build`-এ আছে) লাগে; না থাকলে ImageMagick (`convert`) fallback।
- অন্য ফাইল দিতে: `sudo make install_icons ICON_SRC=/path/to/other.png`।
- `icon.png` না থাকলে বান্ডেল করা `data/androix.svg` ইনস্টল হয় (এবং কারণ জানিয়ে একটি `note:` ছাপে)।

## patch যা বদলায়
- কমান্ড `waydroid` → `androix`; engine `/usr/lib/androix`; unit `androix-container.service` (D-Bus নাম `id.waydro.Container`, `/var/lib/waydroid`, LXC নাম `waydroid` অপরিবর্তিত → আসল `waydroid` প্যাকেজের সঙ্গে একসাথে চলে না)
- desktop entry/menu/directory/polkit লেখা AndroiX branding; অ্যাপ আইকন = repo রুটের `icon.png` (নিচে দেখুন); `icon.png` না থাকলে `data/androix.svg` fallback
- `user_manager.py`: অ্যাপের `.desktop`-এ `Exec=androix app launch …`
- CLI help/hint-এ `androix`; AppStream metainfo আপাতত ইনস্টল হয় না (Phase 11)
- নতুন: `bridge/` (C: `androix-bridge`, `androix-test-client`), `scripts/install-deps-debian13.sh`, `scripts/bench-bridge.py`, `tests/`, `Makefile`-এ `bridge`/`install_bridge`/`test` target

## Phase 3-এ engine-এর ভেতরে যা বদলেছে (সব ছোট)
- `session_manager.py`: `session start --headless` / `ANDROIX_HEADLESS=1` (Wayland socket check বাদ); নতুন D-Bus method `SessionManager.GetState()`; container-এ পৌঁছাতে না পারলে exit code 1 (আগে 0)
- `helpers/lxc.py`: headless session-এ Wayland socket bind নেই, Pulse socket `optional`
- `services/user_manager.py`: Android user unlock হলে `args.android_ready = True`
- `container_manager.py`: `stop()`-এর অসীম busy-loop → ৩০ সেকেন্ডের সীমা; teardown error এখন warning
- নতুন: `tools/actions/runtime.py`, `tools/doctor.py`, `systemd/androix-session.service` (user unit); `androix-container.service`-এ `KillMode=mixed`, `TimeoutStopSec=60`, `ExecStopPost`
- `tools/__init__.py`: engine import ব্যর্থ হলেও `androix doctor` চলে

## Phase 4-এ engine-এর ভেতরে যা বদলেছে (সব ছোট)
- `session_manager.py`: `ANDROIX_LCD_DENSITY` (72..1000) → Android lcd density (`androix start` X11 DPI থেকে হিসাব করে দেয়); Wayland socket না পেলে ত্রুটি-বার্তা এখন `androix start` দেখায়
- `helpers/gpu.py`: `drm_device = none` (waydroid.cfg) → GPU node নেই, software render; `androix display software-render on|off` এটা লেখে
- `actions/app_manager.py`: `showFullUI`-এর "এখনই দেখাও" অংশ আলাদা (`showFullUINow`); `tools/__init__.py`: `session start`-এ `ANDROIX_SHOW_FULL_UI=1` থাকলে boot শেষে সেটা চলে
- নতুন: `tools/actions/display.py`, `tools/doctor.py`-এ `x11-bridge` check, `systemd/androix-bridge.service` + `androix-desktop.service`, `AndroiX.desktop`: `Exec=androix start`, "Show" action

## Phase 5-এ engine-এর ভেতরে যা বদলেছে (সব ছোট)
- `session_manager.py`: `ANDROIX_MODE=desktop|multi` → session-এর `multi_windows`; `config`-এ নতুন key `multi_windows` (ডিফল্ট `None` = কিছু বদলাই না); `helpers/images.py` `make_prop`: `persist.waydroid.multi_windows` লেখে (key থাকলে ও `None` না হলে)
- নতুন: `tools/helpers/uimode.py` (মোডের সংরক্ষণ/বাছাই), `tools/actions/windows.py` (`androix mode`, `androix windows`); `display.py`/`runtime.py`/`arguments.py`: `--mode`, multi মোডে `showFullUI` বাদ
- bridge: `winmap.c`/`png.c` (Wayland/X11-মুক্ত অংশ; zlib লাগে → `zlib1g-dev`), `x11.c`/`wl.c` এখন window-প্রতি অবস্থা রাখে

## জানা সীমা
- Phase 7: clipboard শুধু text; অডিও ও clipboard আসল Android image-এ যাচাই বাকি (`docs/PHASE7_REPORT.md`)।
- Phase 6: ইনপুট আসল Android-এ যাচাই বাকি; Unicode লেখা clipboard+Ctrl+V দিয়ে যায়; host IME চালু থাকলে `libxcb-imdkit`-এর ছোট memory leak আছে।
- Phase 5 (multi-window): Android image আসলে `persist.waydroid.multi_windows=true`-তে task-প্রতি একটি `xdg_toplevel` পাঠায় কিনা, কী `app_id`/title দেয় — **যাচাই বাকি**। Android নিজে window সামনে আনতে পারে না (`xdg_activation` নেই)। `xdg_toplevel.move/resize` উপেক্ষিত (hwcomposer পাঠায় না)।
- Bridge `wl_shm` ও `linux-dmabuf` বোঝে; `wl_drm` ও আসল xdg popup নেই (উপরে "Phase 3 (নতুন prompt)" দেখুন)। আসল image-এ যাচাই বাকি।
- `debian/` বদলানো হয়নি (Phase 11) — এখনকার `.deb` AndroiX নামে ঠিকমতো হবে না।
- Engine আসলে চালানো (binder/LXC/Android boot), `make bridge` (meson), আসল `apt-get`, systemd-এ unit চালানো — Untested (দেখুন `docs/PHASE3_REPORT.md`)।
- `androix stop` = engine-এর `lxc-stop -k` (Android-কে kill করা হয়, নিজের shutdown sequence চালানো হয় না)।

## GNOME integration and the Manager (Phase 10)
- Every launchable Android app gets an icon in GNOME (`waydroid.<package>.desktop`), updated on install and
  uninstall while AndroiX runs. `androix desktop sync|list` refreshes or lists them.
- `androix manager` (or "AndroiX Manager" in the app grid): start/stop/restart, apps, profiles, logs, autostart.
  Needs GTK4 and libadwaita >= 1.5: `sudo scripts/install-deps-debian13.sh --gui`.
- `androix desktop autostart on|off|status`: run `androix start` when you log in.

## Phase 2: Debian packaging

- `apt install ./androix_*.deb`; upgrade ও reinstall-এ container service restart হয়, তাই চালু Android session বন্ধ হয়ে যায়।
- `apt remove`: program যায়, `/var/lib/waydroid` থাকে।
- `apt purge`: `/var/lib/waydroid` (images, profiles, overlay) মুছে যায়। `~/.local/share/waydroid` (Android user data) ও `~/AndroiX-backups` থাকে। Waydroid installed/config-files থাকলে বা কিছু mount থাকলে কিছুই মোছা হয় না।
- Desktop mode login-এ চালু করতে: `systemctl --user enable androix-desktop.service`
- `.deb` যে Python version-এ build হয়, সেই version ছাড়া install হবে না (bundled gbinder)।

## Gaming input — Phase 3: Key Mapping Editor

`androix manager` → **Gaming** ট্যাব:
1. **Screenshot…** দিয়ে গেম window-এর screenshot (title bar ছাড়া) পেছনে বসান।
2. Joystick, Camera ও button টেনে জায়গামতো রাখুন। Button যোগ/বাদ, action-এর নাম (যেমন Fire), joystick-এর key (লিখে Enter), radius ও sensitivity বদলানো যায়।
3. **Save as…** দিয়ে profile বানান, package name দিন, **Apply** করুন। খেলার সময় `Ctrl+Alt+G`।

```bash
androix input game move up i                       # joystick-এর key (সর্বোচ্চ ২টি)
androix input game profile save pubg com.example.game
androix input game profile list | use NAME | rename OLD NEW | delete NAME
androix input game profile export NAME file.json | import file.json
```
- Package দেওয়া profile `androix app launch PACKAGE` (desktop icon থেকেও, যদি সেটি এই command চালায়) করলে নিজে থেকে apply হয়। Android-এর ভেতর থেকে app খুললে বা window বদলালে হয় না।
- যে game-এর profile নেই, সেটিতে আগের mapping থেকে যায়।
- Profile বদলানোর সময় unsaved mapping থাকলে `previous-mapping` নামে রাখা হয়।
- **Untested:** GTK editor আসল desktop-এ এবং mapping আসল Android গেমে চালানো হয়নি।

## Gaming input — Phase 4: Multi-touch ও স্থিতিশীলতা
- একসঙ্গে সর্বোচ্চ: camera + joystick + ৮টি button। বাড়তি চাপা button কোনো finger খালি হলে touch পায়।
- X event এখন প্রতি loop-এর পরেও দেখা হয়, তাই key release XCB-র queue-তে আটকে থাকে না। Latency মাপা হয়নি।
- Keyboard-only, mouse-only ও combined random stress test: `bridge/test/test-gamemap.c`।
- হাতে করার test ও গেম compatibility: `docs/GAMING_TEST.md`। **আসল Android ও গেমে চালানো হয়নি।**
