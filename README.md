# ✈️ Cheap Flight Tracker — Ohio → the world (2027)

Checks fares every 6 hours from **CMH, CLE, CAK, CVG, DAY, PIT, DTW and ORD (Chicago)** and pushes an alert to your phone when:

| Rule | Applies to |
|---|---|
| **10%+ price drop** for a departure month | 🇨🇭 Switzerland · 🇮🇸 Iceland · 🇯🇵 Japan · 🇦🇺 Australia · 🇳🇿 New Zealand · 🇨🇳 Beijing |
| **35%+ below the normal price** | Any destination, including the ones above |

Every fare is a round trip departing in 2027 that lasts **5–18 days**. All airlines are tracked. United fares get a ★, and Star Alliance airlines (bookable with United miles, and so with Chase points moved to United) are tagged. Each alert estimates the cost in Chase points and links to Google Flights and United.com.

Everything is free: GitHub Actions runs it, Travelpayouts supplies the fares, ntfy.sh sends the notifications.

---

## Setup (about 15 minutes)

### 1. Get a free fare-data token
1. Sign up at **travelpayouts.com** (free).
2. Go to **Profile → API token** (sometimes under *Tools → API*) and copy the token.

### 2. Set up phone notifications
1. Install the **ntfy** app ([iOS](https://apps.apple.com/app/ntfy/id1625396347) / [Android](https://play.google.com/store/apps/details?id=io.heckel.ntfy)).
2. Tap **+** and subscribe to a topic with a long random name, e.g. `flights-ohio-k7q2x9vd3m`.
   Anyone who knows the name can read your alerts, so treat it like a password.

*Optional email:* you can also receive alerts by email, for example from Gmail with an [App Password](https://myaccount.google.com/apppasswords). See the secrets table below.

### 3. Put the code on GitHub
1. Create a **private** repo at github.com/new, e.g. `flight-tracker`.
2. Upload every file in this folder, including the `.github` folder. Either drag the files onto the repo page or run:
   ```bash
   cd flight-tracker
   git init && git add . && git commit -m "Flight tracker"
   git branch -M main
   git remote add origin https://github.com/<you>/flight-tracker.git
   git push -u origin main
   ```
3. In the repo, open **Settings → Secrets and variables → Actions → New repository secret** and add:

| Secret | Value | Required? |
|---|---|---|
| `TRAVELPAYOUTS_TOKEN` | the token from step 1 | ✅ |
| `NTFY_TOPIC` | your topic name from step 2 | ✅ for push |
| `SERPAPI_KEY` | your key from serpapi.com (see *Live price check* below) | recommended |
| `SMTP_HOST` | `smtp.gmail.com` | email only |
| `SMTP_PORT` | `465` | email only |
| `SMTP_USER` | your Gmail address | email only |
| `SMTP_PASS` | the 16-character App Password | email only |
| `EMAIL_TO` | where alerts should go | email only |

### 4. Start it
**Actions** tab → enable workflows if asked → **Flight price tracker** → **Run workflow**.
After that it runs every 6 hours by itself. Each run takes about 5–10 minutes and saves fare history to `data/history.json`.

> **Expect a quiet first few days.** A "drop" needs a previous price to compare against, and "normal price" needs at least 6 observations per destination. Most alerts start after 1–3 days. The run log shows the current cheapest fare to each destination, so you can confirm it's working.

---

## Live price check (recommended)
The free fare data is a few days old, so a fare can be gone by the time you look. With a **SerpApi** key, the tracker looks up the **live Google Flights price** for every possible alert before sending it:
- If the live price is still a deal, the alert goes out showing the live price, marked **✅ live price**.
- If it isn't, the alert is skipped, and that fare isn't re-checked for 3 days.

Setup: sign up free at **serpapi.com**, copy your API key from the dashboard, and add it as the `SERPAPI_KEY` secret. The free plan allows 250 searches a month, and the tracker uses at most 230 (8 per run). Run the workflow with **"Only send a test notification"** ticked to confirm the key works: the test message includes a live price.

## Customizing — edit `config.yaml`
- **Airports:** add or remove origins (e.g. `IND`, `ORD`) or destination airports (e.g. `CTS` Sapporo, `ZQN` Queenstown).
- **Thresholds:** `watched_drop_pct: 10`, `below_normal_pct: 35`.
- **Trip length:** `trip_days: {min: 5, max: 18}`.
- **Chase point value:** `chase_cents_per_point` (1.0 is the base rate; legacy Sapphire points and Points Boost fares are worth more).
- **Noise filter:** `min_normal_price: 250` ignores deals to places that are normally cheap anyway.

Commit the change and it takes effect on the next run.

## Local testing
```bash
pip install pyyaml
python -m unittest discover -s tests -v     # offline tests with fake fares
NTFY_TOPIC=your-topic python tracker.py --test-notify
TRAVELPAYOUTS_TOKEN=xxx python tracker.py --dry-run   # live scan, prints alerts, sends nothing
```

## Limitations
- **The fare scan uses cached prices.** Travelpayouts builds its prices from searches people ran in the last few days. The live price check (above) filters out stale fares before alerting; without it, always confirm on Google Flights or United. Smaller airports such as CAK and DAY have fewer cached fares than DTW, PIT or ORD.
- **No award-seat tracking.** It finds cheap *cash* fares, which you can pay for with Chase points through the Chase travel portal. It can't see United saver-award seats (booked with miles); check those on united.com.
- GitHub turns off scheduled workflows in a repo with no activity for 60 days. The tracker commits fare history on every run, which counts as activity, so it should keep running.
