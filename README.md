# Flight scanner

Finds the cheapest round trips in a wide date window, scans again every day, and keeps the price history. It runs free on GitHub and opens as a web app on your phone.

## Set up (about 10 minutes, on a computer)

1. **Get a SerpApi key.** Sign up for the free plan at [serpapi.com](https://serpapi.com/users/sign_up) and copy your private API key.
2. **Create the repository.** On GitHub, make a new **public** repository called `flight-scanner`. Choose "uploading an existing file", then drag in everything from this unzipped folder, including `.github`. Commit.
3. **Add the key.** Go to Settings > Secrets and variables > Actions > New repository secret. Name it `SERPAPI_KEY` and paste the key. Never put the key in a file.
4. **Turn on the website.** Go to Settings > Pages and set Source to **GitHub Actions**.
5. **Run the first scan.** Go to Actions > Scan flights > Run workflow. When it is green, open `https://YOUR-NAME.github.io/flight-scanner/`.

On your phone, open that address and use Share > Add to Home Screen.

A public repository keeps this free. It also means that anyone who finds it can see your route, dates and price history. Your key stays hidden.

## Alerts

You get one when the best fare drops 5% or more below its previous low, or reaches your target price. The scanner opens an issue in your repository, and GitHub emails you about it.

For a push message as well, install the free [ntfy](https://ntfy.sh) app, subscribe to a topic with a long random name, and save that name as a second secret called `NTFY_TOPIC`. Anyone who knows the name can read the messages.

## Change the search

Tap the settings button in the app, change what you like, copy the result, and paste it over `config.json` on GitHub. You can have several searches, and they share the monthly budget.

## How it uses 250 free searches a month

- One search prices every departure date for one trip length. Five trip lengths cost 5 searches per airport.
- Most days it scans one airport. Main airports get twice as many turns.
- What is left goes to detailed checks of the cheapest trips: real flights, travel time and sellers.

The calendar price doesn't include travel time, so it is the lowest a trip can cost. Trips marked "Travel time not checked" may turn out too long or more expensive.

## Good to know

- All prices come from Google Flights through SerpApi, for one adult in economy. Checked bags are usually extra.
- GitHub can start a scan some minutes late.
- GitHub pauses schedules in repositories with no activity for 60 days. Each scan saves its history, which counts as activity.

## For developers

`scan.py` uses only the Python standard library and `index.html` has no build step.

    python3 -m unittest discover tests     # simulated API, no key needed
    SERPAPI_KEY=... python3 scan.py --plan # shows the next scan, spends nothing

Add `?demo` to the app's address to see it with sample data.
