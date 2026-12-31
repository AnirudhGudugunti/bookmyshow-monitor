# BookMyShow Monitor

A local dashboard that watches BookMyShow and sends **high-priority Android alerts through
[ntfy](https://ntfy.sh)** when:

- a matching **showtime opens** (sent as soon as the listing shows it),
- a **sold-out show reopens**, or
- **seats matching your filters** become free (seat numbers are read from the live seat layout).

Each alert shows the movie, theatre, screen, date, time (IST) and, once checked, the seat numbers.
Its **Open in BookMyShow** button opens the exact seat layout in the BookMyShow app through the
small companion APK. You still pick the seats and pay yourself.

```
server/   Python: BookMyShow client + parsers, filters, checker/scheduler, SQLite, ntfy, HTTP API
web/      Dashboard (plain HTML + JavaScript)
android/  Companion app (one Activity, no Gradle) + build script
dist/     bms-alerts-companion.apk (signed)
sim/      BookMyShow simulator + end-to-end check
tests/    Unit and flow tests
```

## 1. Run the dashboard (Windows)

```powershell
powershell -ExecutionPolicy Bypass -File run.ps1
```

Then open <http://127.0.0.1:8787>. The script uses `%USERPROFILE%\devtools\python312` if it exists,
otherwise `python` (3.10 or newer), and installs `curl_cffi` and `pycryptodome` if they're missing.
Watches, alerts and settings are stored in `data\monitor.db`, so they survive restarts. Keep the PC
awake and online while you're monitoring.

## 2. Set up the phone (works over mobile data)

1. Install **ntfy** from the Play Store or F-Droid.
2. Install `dist\bms-alerts-companion.apk`. Copy it to the phone and open it, allowing installs from
   that source when Android asks.
3. In the dashboard's **Settings** card, copy the ntfy topic. A random, hard-to-guess topic is
   created for you.
4. In ntfy, tap **+**, enter the topic and leave **Instant delivery** on if you see it.
   Use **+** rather than an `ntfy://` link. On the F-Droid build, a subscription made from a link
   only polls every few minutes.
5. In Android **Settings → Apps → ntfy → Battery**, choose **Unrestricted**.
6. Open **BMS Alerts**, paste the same server and topic, and tap **Save**.
7. Tap **Send test notification** in the dashboard or in the app. Lock the phone, tap
   **Open in BookMyShow** on the alert, and unlock. BookMyShow opens.

## 3. Add a watch

Paste any of these links:

| Link | What it watches |
|---|---|
| `…/movies/<city>/<movie>/buytickets/ET…/<date>` or `…/<city>/movies/<movie>/ET…` | every theatre showing the movie |
| `…/cinemas/<city>/<cinema>/buytickets/<VENUE>/<date>` | every movie at one cinema |
| `…/movies/<city>/seat-layout/ET…/<VENUE>/<SESSION>/<date>` | seats in one show |

All filters are optional:

- **Date** – a single date, or a range when you also set **To date**.
- **Theatre name contains** for movie links, or **Movie name contains** for cinema links, e.g.
  `AMB, Prasads`.
- **Screen** – matches the screen name or format, e.g. `SCREEN 4, IMAX, PCX`.
- **Showtime** – exact times or ranges, e.g. `18:00-22:30, 9:45 PM`.
- **Rows** (`H, J-L`), **Seat numbers** (`8-20`) and **Min. consecutive seats** (`4`). When any of
  these are set, the monitor reads seat layouts and the alert lists the seats it confirmed are free.

Each watch shows its **last successful check**, its current status and its matching shows. When a
check fails it turns red and shows the error. After 3 failures in a row (configurable), the monitor
also sends a priority-3 ntfy notification.

**Deduplication:** each opening is sent only once, even across restarts. A seat alert repeats only
if new matching seats free up. For seat-layout links with no seat filters, it repeats only when the
show goes from no free seats to some free seats.

## 4. How the hand-off works

Alert buttons use the link `bmsmon://open?seat=<seat-layout URL>&show=<showtimes URL>`. ntfy opens
it like any other link. On the lock screen, Android asks you to unlock first. The companion app then
tries these in order:

1. the exact seat layout in the BookMyShow app (`com.bt.bms`)
2. the showtimes page in the app, when there's no exact link or the app won't accept it
3. the same pages in the browser, when the app isn't installed

It only ever opens `bookmyshow.com` links, so a stray message posted to your topic can't send you
anywhere else.

## Notes and limits

- This uses the same unauthenticated requests the BookMyShow website makes for any visitor, with a
  browser-like TLS fingerprint. It is not an official API. If BookMyShow changes its pages or blocks
  your network, checks will **fail visibly** in the dashboard rather than silently report "no shows".
- Be gentle: the default check interval is 60 s and the minimum is 15 s. Each check reads up to
  7 dates, up to 6 seat layouts and up to 6 cinema pages for screen names.
- Anyone who knows your ntfy topic can read your alerts. Keep it random. For more privacy, use your
  own ntfy server or an access token (in Settings).
- The dashboard listens only on `127.0.0.1`. To change that, set `BMS_HOST` and `BMS_PORT`.

## Tests and verification

```powershell
$py = "$env:USERPROFILE\devtools\python312\python.exe"
& $py -m unittest discover -s tests        # parsers, filters, alert flow vs the simulator
& $py -m sim.verify_e2e                    # simulator -> real dashboard -> ntfy.sh -> read back
```

`sim.verify_e2e` starts the simulator and a real dashboard process. It adds a watch through the API,
opens bookings in the simulator, lets the background scheduler find the opening, then reads the
notifications back from ntfy.sh and checks their text, priority and deep link. It also confirms a
later check sends no duplicates. Add `--topic <your topic>` to get the alerts on your phone.

## Rebuilding the APK

```powershell
powershell -ExecutionPolicy Bypass -File android\build_apk.ps1
```

You need JDK 17 and the Android SDK (`platforms;android-34`, `build-tools;34.0.0`). By default
the script looks in `%USERPROFILE%\devtools`; set `JAVA_HOME` and `ANDROID_HOME` to use other
locations. It runs the router tests, then aapt2 → javac → d8 → zipalign → apksigner. The signing
key is in `android\signing\`. **Back it up**: updates must be signed with the same key.
`android\teststub` is a test-only stand-in for the BookMyShow app, used to check the hand-off on an
emulator. Don't install it on a real phone.
