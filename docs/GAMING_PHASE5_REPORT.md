# Gaming Phase 5: integration ও test-এর অবস্থা

## এই phase-এ পাওয়া ও ঠিক করা
- ৪০টির বেশি key map করলে bridge বাড়তিগুলো নিত না (start-এ হলে চালুই হতো না)। সীমা এখন ৬৪।
- `androix input game map/move/...` দিয়ে বদলানোর পরও mapping আগের profile-এর বলে ধরা হতো, ফলে game launch-এ পরিবর্তন হারাতে পারত। এখন `previous-mapping`-এ থাকে।

## যাচাই

| বিষয় | অবস্থা |
|---|---|
| Gaming: C engine, profile, CLI, settings Python → C | automated test pass |
| Profile apply অন্য input setting না বদলানো, app launch hook | automated test pass |
| Multi-Window, GPU, Clipboard, Drag & Drop, USB, APK install | আগের regression suite; bridge/Android লাগে এমন test skip হয়েছে |
| GTK editor (আসল GTK) | test আছে, CI-তে চলবে; এখানে skip |
| `make install` (staged) | pass |
| Bridge compile, `.deb` build, install/upgrade/remove | **এখানে চালানো যায়নি**; "AndroiX build" workflow করে |
| আসল Android, গেম, USB device, GPU | **Untested** (`docs/GAMING_TEST.md`) |

## জানা সীমা
- Multi-window-এ game mode কোনো একটি window-তে বাঁধা নয়: চালু রেখে অন্য Android app-এ গেলে সেখানেও key touch হয় ও mouse capture হয়। `Ctrl+Alt+G` দিয়ে বন্ধ করুন।
- Profile window বদলালে নিজে থেকে বদলায় না, শুধু `androix app launch`-এ।
