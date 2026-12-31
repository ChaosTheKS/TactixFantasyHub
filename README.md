# Fantasy Hub

A multi-sport fantasy hub: users register, build teams (suggested from scratch or built around chosen athletes), and get
transfer advice from a prediction engine. Admins manage games, athletes, data, subscription tiers, users and payment errors.
Starts with Premier League, Champions League, F1 and NFL. New games are added from the admin pages, no code needed.

## Run it locally

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt

```

On first start the app creates the database, four games, three paid tiers plus a free tier, and **two primary admins**.
Their passwords are written to `instance/initial_credentials.txt` (permissions 0600) unless you set
`FH_ADMIN1_PASSWORD` / `FH_ADMIN2_PASSWORD`. Each primary admin must change the password at first login.
Delete that file once you have saved the passwords.

**Demo data is fictional** (made-up clubs and athletes) so the whole flow can be tried. For real data set `FH_SEED_DEMO=0`
before the first start, then load athletes, fixtures, results and stats from the admin Data page.

On Windows you can instead double-click `start.bat` (creates a virtual environment, installs, starts the site and opens the browser).

Run the tests: `pip install -r requirements-dev.txt && pytest`

## What is in it

| Area | Where |
|---|---|
| Registration, login, team builder, predictions, plans, account | `/` |
| Admin: games and rules, athletes, data, tiers, users, payment errors, admins, audit log | `/admin` |
| Rules per game (types, squad slots, budget, club cap, transfers, chips, scoring) | stored as JSON in the database, edited at Admin, Games |
| Prediction engine | `fantasyhub/predict.py` (simulation) and `scoring.py` |
| Data import (CSV, Excel, manual, API connectors) | `fantasyhub/ingest.py`, Admin, Data |

### Admin access
Two primary admins have everything and are the only ones who can open **Admins**, create more admins and choose which pages
each may open (games, athletes, data, tiers, users, audit). Payment errors show on each user's page under **Users** (and in a
combined list) so support can see what failed, with the gateway's error code, and mark it resolved with a note.
Card numbers are never stored.

### Team limits and plans
Each tier sets how many teams a user may have per game, and whether suggestions and the transfer planner are included.
Admin, Users lets you override one user's limit.

### Mid-season joiners
When creating a team, tick "I am joining mid-season" to enter free transfers, money in the bank and chips left.

## Predictions
1. Load fixtures (next game day) and past results and athlete stats (Admin, Data).
2. Press **Run predictions now**, or schedule `flask --app run predict` (nightly, and after each import).
   `flask --app run fetch-live` runs every API connector and then the predictions.
3. After a game day finishes, import results and stats, then use **Close game day** to add free transfers for every team.

The engine fits team strengths from results, simulates the next game day thousands of times, and outputs each athlete's
expected points with a likely range, plus an estimate of price change if the prediction holds. The squad optimiser then picks the
best squad or transfers within budget, club cap, slot and free-transfer rules. It is a statistical estimate, not a guarantee.

## Payments
* `FH_PAYMENT_GATEWAY=sandbox` (default): test cards only. `4242 4242 4242 4242` succeeds; other listed test cards produce
  decline-type errors so you can see the support flow. Real card numbers are rejected.
* `FH_PAYMENT_GATEWAY=stripe`: set `STRIPE_SECRET_KEY` and `STRIPE_WEBHOOK_SECRET`, point a Stripe webhook at
  `/webhooks/stripe` (events: `checkout.session.completed`, `invoice.payment_failed`, `payment_intent.payment_failed`,
  `customer.subscription.deleted`). **The Stripe path is written from Stripe's documentation but has not been run against Stripe.
  Test it with Stripe test keys before going live.** For India (INR, recurring) check Stripe/Razorpay's current requirements
  such as e-mandates; the payment code is isolated in `payments.py` if you prefer another gateway.
* Renewals are handled by the gateway; run `flask --app run expire-subscriptions` daily to downgrade lapsed plans.

## Verified rules and caveats
Each game's rules page lists what was confirmed against official sources and what was not (Admin, Games, Edit rules).
* EPL (FPL) and UCL Fantasy: confirmed squad shape, budget, club caps, free transfers and hit cost, chips.
* F1 Fantasy: confirmed squad shape, budget, transfers and chips. **Exact points tables could not be retrieved; the scoring is an approximation.**
* NFL: the official game is draft/league based with no budget. This build offers a **weekly salary-cap variant** (assumed) with
  the standard lineup 1 QB, 2 RB, 2 WR, 1 TE, 1 FLEX, 1 K, 1 D/ST. Change it in the rules JSON if you want another format.
* Data feeds from leagues are licensed. The connector only reads JSON APIs you have the right to use.
* Fantasy Hub is not affiliated with any league or official fantasy operator; avoid their names and logos in public branding.

## Server and scaling
* **Pilot, local:** `python run.py`.
* **Low-traffic server:** `docker compose up -d` (copy `.env.example` to `.env`). Put a reverse proxy with HTTPS (Caddy or nginx) in
  front and set `FH_COOKIE_SECURE=1`. SQLite in WAL mode with one gunicorn worker (8 threads) is fine for a pilot.
  Docker files are included but were not built in the environment this project was written in.
* **1000 requests per minute (about 17 per second):** the pages are light and cacheable, but SQLite allows a single writer.
  Move to PostgreSQL (the SQL is plain and isolated in `db.py`, which needs porting), run several app instances behind a
  load balancer, move login throttling and the session secret to Redis or shared config, and run predictions as a background
  job. Predictions run outside request handling already (CLI or admin button). Load test before launch.
* Known limits today: login throttling is in memory per process; the prediction run blocks the admin request that starts it
  (a few seconds with demo data).

## Layout
```
run.py                 launcher (gunicorn target: run:app)
fantasyhub/            app package: app.py, db.py, auth.py, rules.py, predict.py, ingest.py, payments.py, web_*.py
fantasyhub/templates/  pages (admin/ for the back end)     fantasyhub/static/  css and js
tests/                 pytest suite
```
